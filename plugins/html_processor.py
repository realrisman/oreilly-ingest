import re
import shutil
import struct
from pathlib import Path

from bs4 import BeautifulSoup
from .base import Plugin


class HtmlProcessorPlugin(Plugin):
    _GENERIC_FAMILIES = frozenset({
        'serif', 'sans-serif', 'monospace', 'cursive', 'fantasy',
        'system-ui', 'ui-serif', 'ui-sans-serif', 'ui-monospace',
        'ui-rounded', 'math', 'emoji', 'fangsong',
    })

    def process(self, html: str, book_id: str, skip_images: bool = False, path_prefix: str = "") -> tuple[str, list[str]]:
        soup = BeautifulSoup(html, "lxml")
        images_found = []

        content_div = soup.find("div", id="sbo-rt-content")
        if not content_div:
            content_div = soup.body or soup

        self._convert_svg_images(content_div, soup)

        if skip_images:
            self._remove_images(content_div)
            images_found = []
        else:
            images_found = self._rewrite_image_links(content_div, path_prefix)

        self._rewrite_href_links(content_div, book_id)
        self._handle_data_template_styles(content_div)
        self._strip_hidden_content(content_div)

        return str(content_div), images_found

    def _remove_images(self, soup) -> None:
        """Remove all img tags from content"""
        for img in soup.find_all("img"):
            img.decompose()

    def _convert_svg_images(self, content_div, soup):
        for image_tag in content_div.find_all("image"):
            href = image_tag.get("href") or image_tag.get("xlink:href")
            if not href:
                continue

            img_tag = soup.new_tag("img", src=href)
            parent = image_tag.parent
            if parent and parent.name == "svg":
                parent.replace_with(img_tag)
            else:
                image_tag.replace_with(img_tag)

    def _rewrite_image_links(self, soup, path_prefix: str = "") -> list[str]:
        images = []
        for img in soup.find_all("img"):
            src = img.get("src", "")
            if not src:
                continue

            filename = src.split("/")[-1]
            img["src"] = f"{path_prefix}Images/{filename}"
            images.append(src)

            # Strip angle brackets from alt text — Kindle's Mobi builder
            # fails to parse <img> tags containing literal < or > in attributes
            alt = img.get("alt", "")
            if alt and ("<" in alt or ">" in alt):
                img["alt"] = alt.replace("<", "").replace(">", "")

        return images

    def _rewrite_href_links(self, soup, book_id: str):
        for a in soup.find_all("a", href=True):
            href = a["href"]

            if href.startswith("mailto:"):
                continue

            if href.startswith(("http://", "https://")):
                if book_id in href:
                    path = href.split(book_id)[-1].lstrip("/")
                    href = path
                else:
                    continue

            if ".html" in href:
                href = href.replace(".html", ".xhtml")

            a["href"] = href

    def _handle_data_template_styles(self, soup):
        for style in soup.find_all("style"):
            if style.has_attr("data-template"):
                style.string = style["data-template"]
                del style["data-template"]

    def _strip_hidden_content(self, content_div):
        """Remove mobi-only elements and unwrap epub-only wrappers.

        O'Reilly uses span.mobi (display:none) and span.epub (display:inline)
        to serve format-specific content. Strip mobi spans entirely and unwrap
        epub spans to avoid Kindle's E3013 display:none character limit error.
        """
        for el in content_div.find_all("span", class_="mobi"):
            el.decompose()
        for el in content_div.find_all("span", class_="epub"):
            el.unwrap()

    def wrap_xhtml(self, content: str, css_files: list[str], title: str = "") -> str:
        css_links = "\n".join(
            f'<link href="{css}" rel="stylesheet" type="text/css"/>'
            for css in css_files
        )

        return f'''<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="en" xml:lang="en">
<head>
<title>{title}</title>
{css_links}
<style type="text/css">
body{{margin:1em;background-color:transparent!important;}}
#sbo-rt-content *{{text-indent:0pt!important;}}
</style>
</head>
<body>
{content}
</body>
</html>'''

    def inline_css_content_images(self, oebps: Path):
        """Replace CSS content:url() pseudo-element images with inline <img> tags.

        Apple Books doesn't support content:url() in pseudo-elements.
        This parses downloaded CSS for such rules, copies the referenced images
        to Images/ (so they appear in the manifest), injects <img> tags into
        matching XHTML elements, and strips the CSS rules to avoid duplicates.
        """
        styles_dir = oebps / "Styles"
        images_dir = oebps / "Images"
        if not styles_dir.exists():
            return

        # Collect rules from all CSS files
        rules = []  # (selector, img_src_relative_to_xhtml, is_before)
        for css_path in sorted(styles_dir.glob("Style*.css")):
            css_text = css_path.read_text(encoding="utf-8")
            found = self._extract_css_content_url_rules(css_text, styles_dir, images_dir)
            if found:
                rules.extend(found)
                # Strip content:url() from CSS to avoid duplicates
                cleaned = re.sub(
                    r'content\s*:\s*url\([^)]+\)',
                    'content:""',
                    css_text,
                )
                css_path.write_text(cleaned, encoding="utf-8")

        if not rules:
            return

        # Inject <img> into each XHTML file
        for xhtml_path in oebps.glob("*.xhtml"):
            if xhtml_path.name in ("nav.xhtml", "toc.ncx"):
                continue
            self._inject_images_into_xhtml(xhtml_path, rules)

    def _extract_css_content_url_rules(
        self, css_text: str, styles_dir: Path, images_dir: Path
    ) -> list[tuple[str, str, bool]]:
        """Extract (css_selector, image_src, is_before) from content:url() rules.

        Copies referenced images to Images/ so they appear in the EPUB manifest.
        """
        results = []
        for match in re.finditer(
            r'([^{}]+?)\s*\{[^}]*?content\s*:\s*url\(["\']?([^)"\']+)["\']?\)[^}]*\}',
            css_text,
        ):
            selector_raw = match.group(1).strip()
            url_ref = match.group(2)
            if url_ref.startswith("data:"):
                continue

            is_before = ":before" in selector_raw

            # Strip pseudo-element to get the base selector
            selector = re.sub(r"::?(before|after)", "", selector_raw).strip()
            if not selector:
                continue

            # Copy image from Styles/css_assets/ to Images/ for manifest inclusion
            src_file = styles_dir / url_ref
            filename = Path(url_ref).name
            if src_file.exists():
                images_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, images_dir / filename)

            # Reference from Images/ (relative to XHTML in OEBPS)
            img_src = f"Images/{filename}"

            # Handle comma-separated selectors
            for sel in selector.split(","):
                sel = sel.strip()
                if sel:
                    results.append((sel, img_src, is_before))

        return results

    def _inject_images_into_xhtml(
        self,
        xhtml_path: Path,
        rules: list[tuple[str, str, bool]],
    ):
        """Inject <img> tags into XHTML for matching CSS content:url() rules."""
        text = xhtml_path.read_text(encoding="utf-8")
        soup = BeautifulSoup(text, "html.parser")
        modified = False

        for selector, img_src, is_before in rules:
            try:
                elements = soup.select(selector)
            except Exception:
                continue

            for el in elements:
                img_tag = soup.new_tag("img", src=img_src, alt="")
                img_tag["style"] = "max-width:100%;display:block;margin:0 auto"
                if is_before:
                    el.insert(0, img_tag)
                else:
                    el.append(img_tag)
                modified = True

        if modified:
            xhtml_path.write_text(str(soup), encoding="utf-8")

    def detect_cover_image(self, soup) -> str | None:
        for img in soup.find_all("img"):
            src = img.get("src", "").lower()
            alt = img.get("alt", "").lower()
            img_id = img.get("id", "").lower()
            img_class = " ".join(img.get("class", [])).lower()

            if any("cover" in x for x in [src, alt, img_id, img_class]):
                return img.get("src")

        for div in soup.find_all("div"):
            div_id = div.get("id", "").lower()
            div_class = " ".join(div.get("class", [])).lower()

            if "cover" in div_id or "cover" in div_class:
                img = div.find("img")
                if img:
                    return img.get("src")

        return None

    # --- CSS sanitization for EPUB validation ---

    def sanitize_css(self, oebps: Path):
        """Fix EPUB validation issues in downloaded CSS files."""
        styles_dir = oebps / "Styles"
        fonts_dir = oebps / "fonts"
        if not styles_dir.exists():
            return

        font_name_map = self._build_font_name_map(fonts_dir) if fonts_dir.exists() else {}

        for css_path in sorted(styles_dir.glob("Style*.css")):
            css_text = css_path.read_text(encoding="utf-8")
            css_text = self._remove_adobe_hyphenate(css_text)
            css_text = self._remove_display_none_rules(css_text)
            css_text = self._deduplicate_css_selectors(css_text)
            css_text = self._deduplicate_css_properties(css_text)
            css_text = self._add_generic_font_families(css_text)
            css_text = self._fix_font_face_names(css_text, font_name_map)
            css_path.write_text(css_text, encoding="utf-8")

    def _remove_display_none_rules(self, css_text: str) -> str:
        """Remove CSS rules containing display:none (Kindle E3013 compat).

        Also removes the companion span.epub{display:inline} rule since
        epub wrapper spans are unwrapped during HTML processing.
        """
        rules = self._split_css_rules(css_text)
        if not rules:
            return css_text

        result_parts = []
        for selector, full_rule in rules:
            brace_start = full_rule.find('{')
            if brace_start == -1:
                result_parts.append(full_rule)
                continue
            body = full_rule[brace_start:]
            body_lower = body.lower()
            if re.search(r'display\s*:\s*none', body_lower):
                continue
            sel_lower = selector.strip().lower()
            if 'span.epub' in sel_lower and re.search(r'display\s*:\s*inline', body_lower):
                continue
            result_parts.append(full_rule)

        return ''.join(result_parts)

    def _remove_adobe_hyphenate(self, css_text: str) -> str:
        """Remove proprietary adobe-hyphenate CSS property."""
        return re.sub(r'adobe-hyphenate\s*:[^;]*;?\s*', '', css_text)

    def _deduplicate_css_selectors(self, css_text: str) -> str:
        """Remove duplicate CSS rule blocks, keeping the last occurrence."""
        rules = self._split_css_rules(css_text)
        if not rules:
            return css_text

        seen: dict[str, int] = {}
        for i, (selector, full_rule) in enumerate(rules):
            key = self._css_dedup_key(selector, full_rule)
            seen[key] = i

        result_parts = []
        for i, (selector, full_rule) in enumerate(rules):
            key = self._css_dedup_key(selector, full_rule)
            if seen[key] == i:
                result_parts.append(full_rule)

        return ''.join(result_parts)

    def _deduplicate_css_properties(self, css_text: str) -> str:
        """Remove duplicate CSS properties within rule blocks, keeping the last occurrence."""
        rules = self._split_css_rules(css_text)
        if not rules:
            return css_text

        result_parts = []
        for selector, full_rule in rules:
            brace_start = full_rule.find('{')
            if brace_start == -1:
                result_parts.append(full_rule)
                continue

            brace_end = full_rule.rfind('}')
            if brace_end == -1:
                result_parts.append(full_rule)
                continue

            prefix = full_rule[:brace_start + 1]
            suffix = full_rule[brace_end:]
            body = full_rule[brace_start + 1:brace_end]

            sel_lower = selector.strip().lower()
            if sel_lower.startswith(('@media', '@supports', '@keyframes',
                                     '@-webkit-keyframes', '@-moz-keyframes',
                                     '@layer', '@document')):
                body = self._deduplicate_css_properties(body)
                result_parts.append(prefix + body + suffix)
                continue

            declarations = self._split_declarations(body)
            if not declarations:
                result_parts.append(full_rule)
                continue

            seen: dict[str, int] = {}
            for i, decl in enumerate(declarations):
                colon_pos = decl.find(':')
                if colon_pos == -1:
                    continue
                prop_name = decl[:colon_pos].strip().lower()
                seen[prop_name] = i

            deduped = []
            for i, decl in enumerate(declarations):
                colon_pos = decl.find(':')
                if colon_pos == -1:
                    deduped.append(decl)
                    continue
                prop_name = decl[:colon_pos].strip().lower()
                if seen.get(prop_name) == i:
                    deduped.append(decl)

            result_parts.append(prefix + ';'.join(deduped) + suffix)

        return ''.join(result_parts)

    def _split_declarations(self, text: str) -> list[str]:
        """Split CSS declarations by ';', respecting parentheses and quotes."""
        declarations = []
        current: list[str] = []
        paren_depth = 0
        in_quote = None
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if in_quote:
                current.append(ch)
                if ch == '\\' and i + 1 < n:
                    i += 1
                    current.append(text[i])
                elif ch == in_quote:
                    in_quote = None
            elif ch in ('"', "'"):
                in_quote = ch
                current.append(ch)
            elif ch == '(':
                paren_depth += 1
                current.append(ch)
            elif ch == ')':
                paren_depth = max(0, paren_depth - 1)
                current.append(ch)
            elif ch == ';' and paren_depth == 0:
                declarations.append(''.join(current))
                current = []
            else:
                current.append(ch)
            i += 1
        if current:
            declarations.append(''.join(current))
        return [d for d in declarations if d.strip()]

    def _css_dedup_key(self, selector: str, full_rule: str) -> str:
        """Build a dedup key for a CSS rule, including weight/style for @font-face."""
        key = selector.strip()
        if key.startswith('@font-face'):
            parts = ['@font-face']
            family_match = re.search(r'font-family\s*:\s*([^;]+)', full_rule)
            if family_match:
                parts.append(family_match.group(1).strip())
            weight_match = re.search(r'font-weight\s*:\s*([^;]+)', full_rule)
            if weight_match:
                parts.append(f'w:{weight_match.group(1).strip()}')
            style_match = re.search(r'font-style\s*:\s*([^;]+)', full_rule)
            if style_match:
                parts.append(f's:{style_match.group(1).strip()}')
            key = '::'.join(parts)
        return key

    def _split_css_rules(self, css_text: str) -> list[tuple[str, str]]:
        """Split CSS text into (selector, full_rule_text) pairs."""
        rules = []
        i = 0
        n = len(css_text)

        while i < n:
            start = i
            while i < n and css_text[i] in ' \t\n\r':
                i += 1

            if i >= n:
                break

            selector_start = i
            while i < n and css_text[i] not in '{;':
                i += 1

            if i >= n:
                trailing = css_text[start:]
                if trailing.strip():
                    rules.append((css_text[selector_start:].strip(), trailing))
                break

            if css_text[i] == ';':
                i += 1
                rules.append((css_text[selector_start:i].strip(), css_text[start:i]))
                continue

            selector = css_text[selector_start:i].strip()
            depth = 1
            i += 1
            while i < n and depth > 0:
                if css_text[i] == '{':
                    depth += 1
                elif css_text[i] == '}':
                    depth -= 1
                elif css_text[i] in ('"', "'"):
                    quote = css_text[i]
                    i += 1
                    while i < n and css_text[i] != quote:
                        if css_text[i] == '\\':
                            i += 1
                        i += 1
                i += 1

            rules.append((selector, css_text[start:i]))

        return rules

    def _add_generic_font_families(self, css_text: str) -> str:
        """Add generic font family fallback where missing (outside @font-face)."""
        exclude_ranges = []
        for m in re.finditer(r'@font-face\s*\{', css_text):
            start = m.start()
            depth = 1
            j = m.end()
            while j < len(css_text) and depth > 0:
                if css_text[j] == '{':
                    depth += 1
                elif css_text[j] == '}':
                    depth -= 1
                j += 1
            exclude_ranges.append((start, j))

        def in_excluded_range(pos):
            return any(s <= pos < e for s, e in exclude_ranges)

        def replace_font_family(match):
            if in_excluded_range(match.start()):
                return match.group(0)

            prop = match.group(1)
            value = match.group(2)
            terminator = match.group(3)

            families = [f.strip().strip('"').strip("'").lower() for f in value.split(',')]
            if any(f in self._GENERIC_FAMILIES for f in families):
                return match.group(0)

            value_lower = value.lower()
            if 'mono' in value_lower:
                fallback = 'monospace'
            elif any(kw in value_lower for kw in ('georgia', 'times', 'garamond', 'palatino')):
                fallback = 'serif'
            else:
                fallback = 'sans-serif'

            value_clean = value.rstrip()
            important = ''
            if '!important' in value_clean:
                value_clean = value_clean.replace('!important', '').rstrip().rstrip(',')
                important = ' !important'

            return f"{prop}{value_clean},{fallback}{important}{terminator}"

        return re.sub(
            r'(font-family\s*:\s*)([^;{}]+?)(\s*[;}])',
            replace_font_family,
            css_text,
        )

    def _fix_font_face_names(self, css_text: str, font_name_map: dict[str, str]) -> str:
        """Fix font-family names in @font-face to match actual font file names."""
        if not font_name_map:
            return css_text

        def replace_in_font_face(match):
            block = match.group(0)
            src_matches = re.findall(r'url\(["\']?([^)"\']+)["\']?\)', block)
            if not src_matches:
                return block

            actual_name = None
            for src_url in src_matches:
                font_filename = Path(src_url).name
                actual_name = font_name_map.get(font_filename)
                if actual_name:
                    break
            if not actual_name:
                return block

            def fix_family(fm):
                return f'{fm.group(1)}"{actual_name}"{fm.group(3)}'

            return re.sub(
                r'(font-family\s*:\s*)["\']?([^;}"\']+)["\']?(\s*[;}])',
                fix_family,
                block,
            )

        return re.sub(r'@font-face\s*\{[^}]*\}', replace_in_font_face, css_text)

    def _build_font_name_map(self, fonts_dir: Path) -> dict[str, str]:
        """Map font filenames to their actual embedded font names."""
        name_map = {}
        for font_path in fonts_dir.iterdir():
            if font_path.suffix.lower() not in ('.otf', '.ttf'):
                continue
            try:
                name = self._read_font_name(font_path)
                if name:
                    name_map[font_path.name] = name
            except Exception:
                continue
        return name_map

    def _read_font_name(self, font_path: Path) -> str | None:
        """Read the font family name from an OpenType/TrueType font file."""
        data = font_path.read_bytes()
        if len(data) < 12:
            return None

        num_tables = struct.unpack_from('>H', data, 4)[0]

        name_offset = None
        for i in range(num_tables):
            entry_offset = 12 + i * 16
            if entry_offset + 16 > len(data):
                return None
            tag = data[entry_offset:entry_offset + 4]
            if tag == b'name':
                name_offset = struct.unpack_from('>I', data, entry_offset + 8)[0]
                break

        if name_offset is None:
            return None

        if name_offset + 6 > len(data):
            return None
        count = struct.unpack_from('>H', data, name_offset + 2)[0]
        string_offset = struct.unpack_from('>H', data, name_offset + 4)[0]
        storage_start = name_offset + string_offset

        best_name = None
        best_priority = -1

        for i in range(count):
            rec_offset = name_offset + 6 + i * 12
            if rec_offset + 12 > len(data):
                break
            platform_id, encoding_id, language_id, name_id, str_length, str_offset = \
                struct.unpack_from('>HHHHHH', data, rec_offset)

            if name_id not in (1, 4):
                continue

            priority = (2 if name_id == 1 else 1) + (1 if platform_id == 3 else 0)
            if priority <= best_priority:
                continue

            s_start = storage_start + str_offset
            s_end = s_start + str_length
            if s_end > len(data):
                continue

            raw = data[s_start:s_end]
            try:
                if platform_id == 3:
                    name_str = raw.decode('utf-16-be')
                elif platform_id == 1:
                    name_str = raw.decode('mac-roman')
                else:
                    name_str = raw.decode('utf-8', errors='replace')
            except Exception:
                continue

            if name_str:
                best_name = name_str
                best_priority = priority

        return best_name
