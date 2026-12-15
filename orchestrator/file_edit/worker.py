"""Edits files. Standalone on purpose: tools/edit_file.py feeds this source to a
python3 running INSIDE the person's sandbox (so a hostile file can crash or
confuse only that process, and can read nothing but their own folder).

    python3 - '<job json>'
    job    = {"files": [...], "steps": [{"do": "trim", ...}, ...], "out": dir, "name": "optional"}
    prints = one JSON line: {"files": [...], "notes": [...], "text": "..."} or {"error": "..."}

Each step takes the current files and gives the next ones, so "crop it square,
add a caption, make it under 200 KB" is one job.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

IMG = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic"}
VID = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp"}
AUD = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".opus"}
OFFICE = {".docx", ".xlsx", ".pptx"}
NOTES, TEXT = [], []
WORK = None
BASE_FILES = []


class Oops(Exception):
    pass


def kind(p):
    s = Path(p).suffix.lower()
    return "pdf" if s == ".pdf" else "image" if s in IMG else "video" if s in VID else "audio" if s in AUD else s[1:] or "file"


_n = [0]


def tmp(suffix, stem="f"):
    _n[0] += 1
    d = WORK / str(_n[0])
    d.mkdir()
    return d / (stem + suffix)


def run(argv, timeout=100):
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, errors="replace", timeout=timeout)
    if r.returncode:
        tail = [ln for ln in (r.stderr or r.stdout).strip().splitlines() if ln.strip()][-3:]
        raise Oops(f"{Path(str(argv[0])).name} failed: " + " | ".join(tail)[:400])
    return r.stdout


def num(v, default=None):
    if v is None or v == "":
        return default
    try:
        return float(str(v).strip().rstrip("%px"))
    except ValueError:
        raise Oops(f"expected a number, got {v!r}")


def secs(v, default=None):
    """90, "1:30", "00:01:30.5", "45s"."""
    if v is None or v == "":
        return default
    t = str(v).strip().lower().rstrip("s")
    try:
        total = 0.0
        for part in t.split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        raise Oops(f"could not read the time {v!r}; use seconds or m:ss")


def color(v, default="#000000"):
    from PIL import ImageColor

    try:
        return ImageColor.getrgb(str(v or default))[:3]
    except ValueError:
        raise Oops(f"unknown colour {v!r}")


def pages(spec, total):
    """"1-3,5,last" / [1,2] / "odd" -> zero-based list in the order written."""
    if spec in (None, "", "all"):
        return list(range(total))
    if isinstance(spec, (int, float)):
        spec = str(int(spec))
    if isinstance(spec, list):
        spec = ",".join(str(x) for x in spec)
    out = []
    for part in str(spec).lower().replace("last", str(total)).replace("end", str(total)).split(","):
        part = part.strip()
        if part in ("odd", "even"):
            out += [i for i in range(total) if i % 2 == (part == "even")]
            continue
        m = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", part)
        if not m:
            raise Oops(f"could not read pages {spec!r}; write them like 1-3,5")
        a, b = int(m[1]), int(m[2] or m[1])
        if not (1 <= a <= total and 1 <= b <= total):
            raise Oops(f"page {max(a, b)} does not exist: there are {total}")
        out += [i - 1 for i in (range(a, b + 1) if a <= b else range(a, b - 1, -1))]
    return out


def font_file(family="sans", bold=False, italic=False, text=""):
    """A font that has the letters in `text` (Hindi and Gujarati included)."""
    fam = {"sans": "Liberation Sans,Arial,Helvetica", "serif": "Liberation Serif,Times New Roman", "mono": "Liberation Mono,Courier New"}.get(family, family)
    q = fam + (":bold" if bold else "") + (":italic" if italic else "")
    for lang, lo, hi in (("hi", 0x0900, 0x097F), ("gu", 0x0A80, 0x0AFF), ("ta", 0x0B80, 0x0BFF), ("te", 0x0C00, 0x0C7F), ("bn", 0x0980, 0x09FF), ("pa", 0x0A00, 0x0A7F), ("ar", 0x0600, 0x06FF)):
        if any(lo <= ord(c) <= hi for c in text):
            q = f"Noto Sans:lang={lang}" + (":bold" if bold else "")
            break
    if shutil.which("fc-match"):
        f = run(["fc-match", "-f", "%{file}", q]).strip()
        if f:
            return f
    for f in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(f):
            return f
    raise Oops("no font found on this machine")


def changes(step):
    """[(old, new)] from `changes` ({"old": "new"} or [{"find","replace"}]) or find/replace."""
    c = step.get("changes")
    if isinstance(c, dict):
        pairs = list(c.items())
    elif isinstance(c, list):
        pairs = [(x.get("find") or x.get("old"), x.get("replace", x.get("new", ""))) for x in c if isinstance(x, dict)]
    else:
        pairs = [(step.get("find"), step.get("replace", ""))]
    pairs = [(str(a), str(b if b is not None else "")) for a, b in pairs if a]
    if not pairs:
        raise Oops('say what to change: "changes": {"old words": "new words"}')
    return pairs


# ---------------------------------------------------------------- PDF

def _reader(p):
    from pypdf import PdfReader

    r = PdfReader(str(p))
    if r.is_encrypted and not r.decrypt(""):
        raise Oops("this PDF is password-protected; use unlock with its password first")
    return r


def _save(writer, suffix=".pdf"):
    out = tmp(suffix)
    with open(out, "wb") as fh:
        writer.write(fh)
    return out


def _tidy(w):
    """Drop what nothing points to any more (the argument's name changed in pypdf 7)."""
    for kw in ({"remove_unreferenced": True}, {"remove_orphans": True}, {}):
        try:
            return w.compress_identical_objects(**kw)
        except Exception:
            continue


def _copy(p):
    from pypdf import PdfWriter

    return PdfWriter(clone_from=_reader(p))


def pdf_pages(p, s):
    w = _copy(p)
    keep = pages(s.get("pages"), len(w.pages))
    from pypdf import PdfWriter

    new = PdfWriter()
    for i in keep:
        new.add_page(w.pages[i])
    return _save(new)


def pdf_delete(p, s):
    total = len(_reader(p).pages)
    gone = set(pages(s.get("pages"), total))
    if len(gone) >= total:
        raise Oops("that would delete every page")
    return pdf_pages(p, {"pages": [i + 1 for i in range(total) if i not in gone]})


def pdf_split(p, s):
    total, out = len(_reader(p).pages), []
    parts = s.get("parts") or [str(i + 1) for i in range(total)]
    if len(parts) > 60:
        raise Oops("that would make more than 60 files; give `parts` like [\"1-5\", \"6-10\"]")
    for part in parts:
        made = pdf_pages(p, {"pages": part})
        named = made.with_name(f"{Path(BASE_FILES[0]).stem}_{str(part).replace(',', '_')}.pdf")
        out.append(made.rename(named))
    return out


def pdf_rotate(p, s):
    w = _copy(p)
    for i in pages(s.get("pages"), len(w.pages)):
        w.pages[i].rotate(int(num(s.get("degrees"), 90)))
    return _save(w)


def _overlay(w, i, svg, extra_css=""):
    """Draw SVG (top-left origin, in points) on page i."""
    import io

    from pypdf import PdfReader, Transformation
    from weasyprint import HTML

    page = w.pages[i]
    if page.get("/Rotate"):
        page.transfer_rotation_to_content()
    box = page.cropbox
    width, height = float(box.width), float(box.height)
    html = (f"<style>@page{{size:{width}pt {height}pt;margin:0}}body{{margin:0}}svg{{display:block}}{extra_css}</style>"
            f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{width}pt" height="{height}pt" viewBox="0 0 {width} {height}">{svg}</svg>')

    def only_data(url, *a, **k):
        from weasyprint import default_url_fetcher

        if not url.startswith("data:"):
            raise ValueError("outside reference")
        return default_url_fetcher(url, *a, **k)

    over = PdfReader(io.BytesIO(HTML(string=html, url_fetcher=only_data).write_pdf())).pages[0]
    page.merge_transformed_page(over, Transformation().translate(float(box.left), float(box.bottom)))


def _esc(t):
    import html

    return html.escape(str(t), quote=True)


def _rgb(c):
    return "rgb(%d,%d,%d)" % tuple(c[:3])


_FONTS = "'Liberation Sans',Arial,Helvetica,'Noto Sans','Noto Sans Devanagari','Noto Sans Gujarati',sans-serif"


def _place(pos, W, H, w, h, margin):
    pos = str(pos or "bottom right").lower().replace("-", " ").replace("_", " ")
    x = margin if "left" in pos else W - w - margin if "right" in pos else (W - w) / 2
    y = margin if "top" in pos else H - h - margin if "bottom" in pos else (H - h) / 2
    return x, y


def _measure(text, size, family="sans", bold=False, italic=False):
    from PIL import ImageFont

    return ImageFont.truetype(font_file(family, bold, italic, text), 200).getlength(text) * size / 200


def pdf_replace(p, s, redact=False):
    import ctypes

    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    pairs = changes(s) if not redact else [(t, "") for t in (s.get("texts") or [s.get("text")]) if t]
    if not pairs:
        raise Oops('give the words to black out: "texts": ["..."]')
    doc = pdfium.PdfDocument(str(p))
    which = pages(s.get("pages"), len(doc))
    plan, hits, tight = {}, {a: 0 for a, _ in pairs}, False
    for i in which:
        page = doc[i]
        tp = page.get_textpage()
        total, swaps = tp.count_chars(), []
        for old, new in pairs:
            search = tp.search(re.sub(r"\s+", " ", old), match_case=bool(s.get("match_case", not redact)))
            while True:
                got = search.get_next()
                if not got:
                    break
                if not any(a < got[0] + got[1] and got[0] < a + n for a, n, _ in swaps):
                    swaps.append((got[0], got[1], new))
                    hits[old] += 1
        if not swaps:
            page.close()
            continue
        bitmap, cb = page.render(scale=2).to_pil().convert("RGB"), page.get_cropbox()

        def char(k):
            l_, r_, b_, t_, ox, oy = (ctypes.c_double() for _ in range(6))
            raw.FPDFText_GetCharBox(tp, k, l_, r_, b_, t_)
            raw.FPDFText_GetCharOrigin(tp, k, ox, oy)
            size, mat = raw.FPDFText_GetFontSize(tp, k), raw.FS_MATRIX()
            if raw.FPDFText_GetMatrix(tp, k, mat):
                size *= max(abs(mat.d), abs(mat.b)) or 1
            buf, flags = ctypes.create_string_buffer(256), ctypes.c_int()
            raw.FPDFText_GetFontInfo(tp, k, buf, 256, flags)
            R, G, B, A = (ctypes.c_uint() for _ in range(4))
            raw.FPDFText_GetFillColor(tp, k, R, G, B, A)
            return dict(k=k, ch=chr(raw.FPDFText_GetUnicode(tp, k)), l=l_.value, r=r_.value, b=b_.value, t=t_.value, x=ox.value, y=oy.value, size=size,
                        font=buf.value.decode("utf-8", "ignore").split("+")[-1], weight=raw.FPDFText_GetFontWeight(tp, k), flags=flags.value, color=(R.value, G.value, B.value))

        swaps.sort()
        done_to = -1
        for at, n, new in swaps:
            if at < done_to:
                continue                      # already written as part of the line before it
            # The rest of the line moves with the change, so a longer name pushes the words
            # after it along instead of running over them, and a shorter one leaves no hole.
            k, lines = at, []
            while k < total:
                c = char(k)
                if c["ch"] in "\r\n":
                    k += 1
                    if k >= at + n:
                        break
                    continue
                if lines and abs(c["y"] - lines[-1][-1]["y"]) > 1.2 and c["ch"] != " ":
                    if k >= at + n:
                        break
                    lines.append([c])
                elif not lines:
                    lines.append([c])
                else:
                    last = next((q for q in reversed(lines[-1]) if q["ch"] != " "), lines[-1][-1])
                    if k >= at + n and c["ch"] != " " and c["l"] - last["r"] > 1.6 * c["size"]:
                        break                 # the next column of a table stays where it is
                    if redact and k >= at + n:
                        break
                    lines[-1].append(c)
                k += 1
            nxt = char(k) if k < total else None
            done_to = k
            for m, line in enumerate(lines):
                solid = [c for c in line if c["ch"] != " "] or line
                x0, x1 = line[0]["x"], max(c["r"] for c in solid)
                y0, y1 = min(c["b"] for c in solid), max(c["t"] for c in solid)
                runs = []
                for c in line:
                    swap = next((w for w in swaps if w[0] <= c["k"] < w[0] + w[1]), None)
                    text = c["ch"] if swap is None else swap[2] if c["k"] == swap[0] else ""
                    style = (c["font"], round(c["size"], 1), c["weight"], c["flags"], c["color"])
                    if runs and runs[-1][1] == style:
                        runs[-1][0] += text
                        runs[-1][2] += c["ch"]
                    else:
                        runs.append([text, style, c["ch"]])
                room = page.get_width() - 20 - x0
                if nxt and abs(nxt["y"] - line[0]["y"]) < 1.2 and nxt["l"] > x1:
                    room = nxt["l"] - x0 - 4
                px = [max(0, int((x0 - cb[0] - 1) * 2)), max(0, int((cb[3] - y1 - 1) * 2)), int((x1 - cb[0] + 1) * 2), int((cb[3] - y0 + 1) * 2)]
                px = [px[0], px[1], min(bitmap.width, max(px[2], px[0] + 2)), min(bitmap.height, max(px[3], px[1] + 2))]
                area = bitmap.crop(px)
                bg = max(area.getcolors(area.width * area.height) or [(1, (255, 255, 255))])[1]
                plan.setdefault(i, []).append(dict(x0=x0, x1=x1, y0=y0, y1=y1, base=line[0]["y"], size=max(c["size"] for c in line), runs=runs, room=room, bg=bg, left=cb[0], top=cb[3]))
        page.close()
    missed = [a for a, n in hits.items() if not n]
    if missed and not plan:
        scan = not any(doc[i].get_textpage().count_chars() for i in which)
        raise Oops("not found in the PDF's text: " + "; ".join(repr(m) for m in missed) + (". This is a scan: its text is a picture. Cover and rewrite it with add_text, or use make_image on the page as a picture" if scan else ". Use do=info to see its exact words"))
    if missed:
        NOTES.append("not found, so left alone: " + "; ".join(repr(m) for m in missed))
    doc.close()
    if redact:
        return _black_out(p, plan)
    w = _copy(p)
    for i, spots in plan.items():
        svg = []
        for c in spots:
            x, y, pad = c["x0"] - c["left"], c["top"] - c["base"], c["size"] * 0.06
            hi, lo = max(c["y1"], c["base"] + c["size"] * .74), min(c["y0"], c["base"] - c["size"] * .2)
            svg.append(f'<rect x="{x - pad:.2f}" y="{c["top"] - hi - pad:.2f}" width="{c["x1"] - c["x0"] + 2 * pad:.2f}" height="{hi - lo + 2 * pad:.2f}" fill="{_rgb(c["bg"])}"/>')
            parts, was, now = [], 0.0, 0.0
            for text, (font, size, weight, flags, rgb), old in c["runs"]:
                name = font.lower()
                fam = "serif" if re.search(r"times|serif|roman|georgia|garamond|cambria|book", name) and "sans" not in name else "mono" if re.search(r"cour|mono|consol", name) else "sans"
                bold, italic = weight >= 600 or "bold" in name or "black" in name, "ital" in name or "obliq" in name or bool(flags & 64)
                was += _measure(old, size, fam, bold, italic)
                wide = _measure(text, size, fam, bold, italic)
                css = {"serif": "'Liberation Serif','Times New Roman',serif", "mono": "'Liberation Mono','Courier New',monospace"}.get(fam, _FONTS)
                if text:
                    parts.append(f'<text xml:space="preserve" x="{now:.2f}" y="0" font-family="{css}" font-size="{size:.2f}" font-weight="{"bold" if bold else "normal"}" '
                                 f'font-style="{"italic" if italic else "normal"}" fill="{_rgb(rgb)}">{_esc(text).replace(" ", "&#160;")}</text>')
                now += wide
            look = (c["x1"] - c["x0"]) / was if was else 1        # how wide the document's own font runs next to ours
            look = look if 0.8 < look < 1.2 else 1
            fit = min(1, c["room"] / (now * look)) if now else 1
            tight = tight or fit < 0.85
            if parts:
                svg.append(f'<g transform="translate({x:.2f} {y:.2f}) scale({look * fit:.4f} 1)">{"".join(parts)}</g>')
        _overlay(w, i, "".join(svg))
    if tight:
        NOTES.append("some new words are longer than the line has room for, so that line is squeezed; look at the result")
    NOTES.append(f"changed {sum(hits.values())} place(s) on page(s) " + ", ".join(str(i + 1) for i in sorted(plan)))
    NOTES.append("the old words are covered, not deleted from inside the file; to hide something confidential use redact")
    return _save(w)


def _black_out(p, plan):
    """Pages with something blacked out become pictures, so nothing is left underneath."""
    import pypdfium2 as pdfium
    from PIL import ImageDraw
    from pypdf import PdfReader

    w, doc = _copy(p), pdfium.PdfDocument(str(p))
    for i, spots in plan.items():
        page = doc[i]
        img = page.render(scale=2.5).to_pil().convert("RGB")
        d = ImageDraw.Draw(img)
        for c in spots:
            d.rectangle([(c["x0"] - c["left"] - 1) * 2.5, (c["top"] - c["y1"] - 1.5) * 2.5, (c["x1"] - c["left"] + 1) * 2.5, (c["top"] - c["y0"] + 1.5) * 2.5], fill="black")
        one = tmp(".pdf")
        img.save(one, "PDF", resolution=180, quality=88)
        w.insert_page(PdfReader(str(one)).pages[0], i)
        del w.pages[i + 1]
    NOTES.append("blacked out for good: page(s) " + ", ".join(str(i + 1) for i in sorted(plan)) + " are now pictures, with nothing readable underneath")
    _tidy(w)
    return _save(w)


def pdf_text(p, s):
    w = _copy(p)
    text, size = str(s.get("text") or ""), num(s.get("size"), 12)
    if not text:
        raise Oops("text is empty")
    for i in pages(s.get("pages", s.get("page", 1)), len(w.pages)):
        W, H = float(w.pages[i].cropbox.width), float(w.pages[i].cropbox.height)
        lines = text.split("\n")
        wide = max(_measure(t, size, bold=bool(s.get("bold"))) for t in lines)
        if s.get("x") is not None:
            x, y = num(s["x"]), num(s.get("y"), 72)
        else:
            x, y = _place(s.get("position", "bottom left"), W, H, wide, size * 1.3 * len(lines), 36)
        svg = "".join(f'<text x="{x:.1f}" y="{y + size + n * size * 1.3:.1f}" font-family="{_FONTS}" font-size="{size}" font-weight="{"bold" if s.get("bold") else "normal"}" '
                      f'fill="{_rgb(color(s.get("color")))}">{_esc(t)}</text>' for n, t in enumerate(lines))
        _overlay(w, i, svg)
    return _save(w)


def _data_uri(path, max_px=1600):
    import base64
    import io

    im = open_image(path)
    im.thumbnail((max_px, max_px))
    b = io.BytesIO()
    im.convert("RGBA").save(b, "PNG")
    return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode(), im.width, im.height


def pdf_image(p, s):
    """A signature, stamp or logo placed on pages."""
    uri, iw, ih = _data_uri(extra(s, "image"))
    w = _copy(p)
    for i in pages(s.get("pages", s.get("page", "last")), len(w.pages)):
        W, H = float(w.pages[i].cropbox.width), float(w.pages[i].cropbox.height)
        bw = num(s.get("width"), 130)
        bh = bw * ih / iw
        x, y = (num(s["x"]), num(s.get("y"), 72)) if s.get("x") is not None else _place(s.get("position"), W, H, bw, bh, 40)
        _overlay(w, i, f'<image x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" xlink:href="{uri}"/>')
    return _save(w)


def pdf_watermark(p, s):
    w = _copy(p)
    text = str(s.get("text") or "DRAFT")
    for i in pages(s.get("pages"), len(w.pages)):
        W, H = float(w.pages[i].cropbox.width), float(w.pages[i].cropbox.height)
        size = num(s.get("size")) or min(90, 0.72 * (W * W + H * H) ** 0.5 / max(_measure(text, 1, bold=True), 1))
        _overlay(w, i, f'<text x="{-_measure(text, size, bold=True) / 2:.1f}" y="{size * .35:.1f}" transform="translate({W / 2} {H / 2}) rotate(-40)" font-family="{_FONTS}" font-weight="bold" '
                       f'font-size="{size:.1f}" fill="{_rgb(color(s.get("color"), "#888888"))}" fill-opacity="{num(s.get("opacity"), .22)}">{_esc(text)}</text>')
    return _save(w)


def pdf_numbers(p, s):
    w = _copy(p)
    which, total = pages(s.get("pages"), len(w.pages)), len(w.pages)
    start, fmt = int(num(s.get("start"), 1)), str(s.get("format") or "{n}")
    for n, i in enumerate(which):
        W, H = float(w.pages[i].cropbox.width), float(w.pages[i].cropbox.height)
        t = fmt.replace("{n}", str(start + n)).replace("{total}", str(total))
        x, y = _place(s.get("position", "bottom center"), W, H, _measure(t, 10), 10, 24)
        _overlay(w, i, f'<text x="{x:.1f}" y="{y + 9:.1f}" font-family="{_FONTS}" font-size="10" fill="#444">{_esc(t)}</text>')
    return _save(w)


def pdf_form(p, s):
    w = _copy(p)
    fields = w.get_fields() or {}
    values = s.get("values") or {}
    if not fields:
        raise Oops("this PDF has no fillable fields; use add_text to write on it at a position")
    unknown = [k for k in values if k not in fields]
    if unknown:
        raise Oops(f"no field named {unknown}; its fields are: " + ", ".join(list(fields)[:60]))
    for page in w.pages:
        if "/Annots" in page:
            w.update_page_form_field_values(page, {k: str(v) for k, v in values.items()}, auto_regenerate=False, flatten=bool(s.get("flatten")))
    return _save(w)


def pdf_protect(p, s):
    if not s.get("password"):
        raise Oops("give a password")
    w = _copy(p)
    w.encrypt(str(s["password"]), algorithm="AES-256")
    return _save(w)


def pdf_unlock(p, s):
    from pypdf import PdfReader, PdfWriter

    r = PdfReader(str(p))
    if r.is_encrypted and not r.decrypt(str(s.get("password") or "")):
        raise Oops("that password does not open this PDF")
    w = PdfWriter()
    for page in r.pages:
        w.add_page(page)
    return _save(w)


def pdf_compress(p, s):
    """Pictures are re-saved smaller; text stays text."""
    import io

    from PIL import Image

    before, target = p.stat().st_size, num(s.get("max_kb"), num(s.get("max_mb"), 0) * 1024)
    best = p
    for longest, quality in ((1600, 72), (1200, 60), (900, 45)):
        w = _copy(p)
        done = set()
        for page in w.pages:
            for im in list(page.images):
                ref = getattr(im, "indirect_reference", None)
                if ref is None or ref.idnum in done:
                    continue
                done.add(ref.idnum)
                try:
                    pic = im.image
                    if pic is None or pic.mode in ("1", "P", "RGBA", "LA") or pic.width * pic.height < 40_000:
                        continue
                    pic = pic.convert("RGB")
                    pic.thumbnail((longest, longest), Image.LANCZOS)
                    b = io.BytesIO()
                    pic.save(b, "JPEG", quality=quality)
                    if len(b.getvalue()) < len(im.data):
                        im.replace(pic, quality=quality)
                except Exception:
                    continue
            page.compress_content_streams()
        _tidy(w)
        made = _save(w)
        if made.stat().st_size < best.stat().st_size:
            best = made
        if not target or best.stat().st_size <= target * 1024:
            break
    NOTES.append(f"size {_size(before)} -> {_size(best.stat().st_size)}" + (" (it could not be made as small as asked without turning its text into pictures)" if target and best.stat().st_size > target * 1024 else ""))
    return best


def pdf_images(p, s):
    import pypdfium2 as pdfium

    doc, out = pdfium.PdfDocument(str(p)), []
    ext = "." + str(s.get("to") or "png").lower().lstrip(".").replace("jpeg", "jpg")
    which = pages(s.get("pages"), len(doc))[:60]
    for i in which:
        img = doc[i].render(scale=num(s.get("dpi"), 150) / 72).to_pil().convert("RGB")
        f = tmp(ext, f"{Path(BASE_FILES[0]).stem}_page{i + 1}" if len(which) > 1 else Path(BASE_FILES[0]).stem)
        img.save(f, quality=90)
        out.append(f)
    return out


def pdf_preview(p, s):
    """Page pictures for looking at on a screen: light, and at most `limit` of them."""
    import pypdfium2 as pdfium

    doc, out = pdfium.PdfDocument(str(p)), []
    for i in range(min(len(doc), int(num(s.get("limit"), 40)))):
        page = doc[i]
        w, h = page.get_size()
        f = tmp(".jpg", f"p{i + 1:03d}")
        page.render(scale=min(1500 / max(w, 1), 2200 / max(h, 1), 3)).to_pil().convert("RGB").save(f, quality=80)
        out.append(f)
        page.close()
    return out


# ------------------------------------------------------------- Office

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _zip_edit(p, edit):
    """Rewrite parts of an Office file, leaving everything else byte for byte."""
    import zipfile

    out = tmp(Path(p).suffix)
    with zipfile.ZipFile(p) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            new = edit(item.filename, data)
            if new is not False:
                dst.writestr(item, data if new is None else new)
    return out


def _xml(data):
    from lxml import etree

    return etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True))


def _dump(root):
    from lxml import etree

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _swap(texts, old, new):
    """Replace inside words that are split over several <t> pieces, keeping each
    piece's own style: the new words take the style of where the old began."""
    n = 0
    while True:
        whole = "".join(t.text or "" for t in texts)
        at = whole.find(old, _swap.after)
        if at < 0:
            _swap.after = 0
            return n
        n, end, pos, first = n + 1, at + len(old), 0, True
        for t in texts:
            s = t.text or ""
            a, b = max(at - pos, 0), min(end - pos, len(s))
            if a < b:
                t.text = s[:a] + (new if first else "") + s[b:]
                t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                first = False
            pos += len(s)
        _swap.after = at + len(new)


_swap.after = 0


def office_replace(p, s):
    pairs, ext = changes(s), Path(p).suffix.lower()
    hits = {a: 0 for a, _ in pairs}
    part = {".docx": r"word/(document|header\d*|footer\d*|footnotes|comments)\.xml$", ".pptx": r"ppt/(slides/slide\d+|notesSlides/notesSlide\d+|charts/chart\d+)\.xml$",
            ".xlsx": r"xl/(sharedStrings|worksheets/sheet\d+)\.xml$"}[ext]
    para, t_tag = {".docx": (W_NS + "p", W_NS + "t"), ".pptx": (A_NS + "p", A_NS + "t"), ".xlsx": (None, S_NS + "t")}[ext]

    def edit(name, data):
        if not re.match(part, name):
            return None
        root, touched = _xml(data), False
        groups = root.iter(para) if para else [e for e in root.iter(S_NS + "si", S_NS + "is")]
        for g in list(groups):
            texts = [t for t in g.iter(t_tag)]
            if not texts:
                continue
            for old, new in pairs:
                got = _swap(texts, old, new)
                hits[old] += got
                touched = touched or bool(got)
                if got and para and not new and not "".join(t.text or "" for t in texts).strip() and g.getparent() is not None and len(g.getparent().findall(para)) > 1:
                    g.getparent().remove(g)          # an emptied line goes, bullet and all
        return _dump(root) if touched else None

    out = _zip_edit(p, edit)
    missed = [a for a, n in hits.items() if not n]
    if len(missed) == len(pairs):
        raise Oops("not found: " + "; ".join(repr(m) for m in missed) + ". Use do=info to see the exact words")
    if missed:
        NOTES.append("not found, so left alone: " + "; ".join(repr(m) for m in missed))
    NOTES.append(f"changed {sum(hits.values())} place(s)")
    return _xlsx_refresh(out) if ext == ".xlsx" else out


def _col(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref)[0]:
        n = n * 26 + ord(ch) - 64
    return n


def xlsx_cells(p, s):
    """Set cells, keeping charts, styles and everything else as they are."""
    import zipfile

    from lxml import etree

    cells = s.get("cells") or {}
    if not isinstance(cells, dict) or not cells:
        raise Oops('give "cells": {"B2": 450, "C10": "=SUM(C2:C9)"}')
    with zipfile.ZipFile(p) as z:
        wb, rels = _xml(z.read("xl/workbook.xml")), _xml(z.read("xl/_rels/workbook.xml.rels"))
    rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    sheets = {e.get("name"): next(r.get("Target") for r in rels if r.get("Id") == e.get(rid)) for e in wb.iter(S_NS + "sheet")}
    by_part = {}
    for ref, value in cells.items():
        m = re.fullmatch(r"(?:'?([^'!]+)'?!)?\$?([A-Za-z]{1,3})\$?(\d+)", str(ref).strip())
        sheet = (m[1] if m and m[1] else s.get("sheet")) or next(iter(sheets))
        if not m or sheet not in sheets:
            raise Oops(f"could not find cell {ref!r}; the sheets are: {', '.join(sheets)}")
        target = sheets[sheet].lstrip("/")
        by_part.setdefault(target if target.startswith("xl/") else "xl/" + target, {})[m[2].upper() + m[3]] = value

    def edit(name, data):
        if name == "xl/calcChain.xml":
            return False
        if name == "[Content_Types].xml":
            root = _xml(data)
            for e in list(root):
                if e.get("PartName") == "/xl/calcChain.xml":
                    root.remove(e)
            return _dump(root)
        if name == "xl/_rels/workbook.xml.rels":
            root = _xml(data)
            for e in list(root):
                if str(e.get("Target", "")).endswith("calcChain.xml"):
                    root.remove(e)
            return _dump(root)
        if name not in by_part:
            return None
        root = _xml(data)
        grid = root.find(S_NS + "sheetData")
        for ref, value in by_part[name].items():
            rn = int(re.search(r"\d+", ref)[0])
            row = next((r for r in grid if int(r.get("r", 0)) == rn), None)
            if row is None:
                row = etree.Element(S_NS + "row", r=str(rn))
                grid.insert(sum(1 for r in grid if int(r.get("r", 0)) < rn), row)
            cell = next((c for c in row if c.get("r") == ref), None)
            if cell is None:
                cell = etree.Element(S_NS + "c", r=ref)
                above = next((c for r in reversed(list(grid)) if int(r.get("r", 0)) < rn for c in r if _col(c.get("r")) == _col(ref)), None)
                if above is not None and above.get("s"):
                    cell.set("s", above.get("s"))      # a new row looks like the one above it
                row.insert(sum(1 for c in row if _col(c.get("r")) < _col(ref)), cell)
            for child in list(cell):
                cell.remove(child)
            cell.attrib.pop("t", None)
            if value is None or value == "":
                continue
            text = str(value)
            plain = text.replace(",", "") if re.fullmatch(r"-?\d{1,3}(,\d{2,3})+(\.\d+)?", text) else text
            if text.startswith("="):
                etree.SubElement(cell, S_NS + "f").text = text[1:]
            elif isinstance(value, (int, float)) and not isinstance(value, bool) or re.fullmatch(r"-?(0|[1-9]\d{0,14})(\.\d+)?", plain):
                etree.SubElement(cell, S_NS + "v").text = plain
            else:
                cell.set("t", "inlineStr")
                t = etree.SubElement(etree.SubElement(cell, S_NS + "is"), S_NS + "t")
                t.text = text
        return _dump(root)

    return _xlsx_refresh(_zip_edit(p, edit))


def _xlsx_refresh(p):
    """Put freshly worked-out results behind the formulas, so a preview that
    cannot calculate (a phone) shows the new totals; report any error."""
    import zipfile

    from lxml import etree

    with zipfile.ZipFile(p) as z:
        sheet_parts = sorted((n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), key=lambda n: int(re.search(r"(\d+)\.xml", n)[1]))
        has = any(b"<f" in z.read(n) for n in sheet_parts)
        wb, rels = _xml(z.read("xl/workbook.xml")), _xml(z.read("xl/_rels/workbook.xml.rels"))
    soffice = shutil.which("soffice")
    if not has or not soffice:
        return p
    from openpyxl import load_workbook

    def forget(name, data):
        # Without the old answers LibreOffice has to work every formula out again.
        if not re.match(r"xl/worksheets/sheet\d+\.xml$", name):
            return None
        root = _xml(data)
        for c in root.iter(S_NS + "c"):
            if c.find(S_NS + "f") is not None and c.find(S_NS + "v") is not None:
                c.remove(c.find(S_NS + "v"))
        return _dump(root)

    try:
        calc = load_workbook(_soffice(_zip_edit(p, forget), "xlsx"), data_only=True)
    except Exception:
        return p
    rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    names = {"xl/" + next(r.get("Target") for r in rels if r.get("Id") == e.get(rid)).lstrip("/").replace("xl/", "", 1): e.get("name") for e in wb.iter(S_NS + "sheet")}
    bad = []

    def edit(name, data):
        if name not in names or names[name] not in calc.sheetnames:
            return None
        root, ws = _xml(data), calc[names[name]]
        for c in root.iter(S_NS + "c"):
            if c.find(S_NS + "f") is None:
                continue
            v = ws[c.get("r")].value
            old = c.find(S_NS + "v")
            if old is not None:
                c.remove(old)
            c.attrib.pop("t", None)
            if isinstance(v, str) and v.startswith(("#", "Err:")):
                bad.append(f"{names[name]}!{c.get('r')} {v}")
            if v is None or hasattr(v, "isoformat"):
                continue
            if isinstance(v, (str, bool)):
                c.set("t", "b" if isinstance(v, bool) else "str")
            etree.SubElement(c, S_NS + "v").text = str(int(v)) if isinstance(v, bool) else str(v)
        return _dump(root)

    out = _zip_edit(p, edit)
    if bad:
        NOTES.append("these formulas give errors: " + ", ".join(bad[:8]))
    return out


def pptx_slides(p, s, delete=False):
    from pptx import Presentation

    deck = Presentation(str(p))
    ids = deck.slides._sldIdLst
    total = len(ids)
    which = pages(s.get("pages", s.get("slides")), total)
    keep = [i for i in range(total) if i not in which] if delete else which
    if not keep:
        raise Oops("that would delete every slide")
    items = list(ids)
    for i, el in enumerate(items):
        if i not in keep:
            deck.part.drop_rel(el.rId)
        ids.remove(el)
    for i in keep:
        ids.append(items[i])
    out = tmp(".pptx")
    deck.save(out)
    return out


def _soffice(p, to, infilter=None):
    d = tmp("").parent
    src = d / ("in" + Path(p).suffix)
    shutil.copyfile(p, src)
    run(["soffice", f"-env:UserInstallation=file://{d}/profile", "--headless", *([f"--infilter={infilter}"] if infilter else []), "--convert-to", to, "--outdir", d / "made", src], 80)
    made = list((d / "made").glob("*"))
    if not made:
        raise Oops(f"could not convert {Path(p).suffix} to {to}")
    return made[0]


# ------------------------------------------------------------- images

def open_image(p):
    from PIL import Image, ImageOps

    if Path(p).suffix.lower() == ".heic":
        try:
            import pillow_heif

            pillow_heif.register_heif_opener()
        except ImportError:
            raise Oops("HEIC photos can't be opened here; ask for a JPG or PNG")
    Image.MAX_IMAGE_PIXELS = 120_000_000
    im = ImageOps.exif_transpose(Image.open(p))
    if im.mode == "RGBA" and im.split()[3].getextrema()[0] == 255:
        return im.convert("RGB")                     # nothing is see-through, so treat it as a plain photo
    return im.convert("RGBA") if im.mode in ("P", "LA", "PA") or "transparency" in im.info else im if im.mode in ("RGB", "RGBA", "L") else im.convert("RGB")


def save_image(im, like, quality=93):
    ext = Path(like).suffix.lower()
    ext = ext if ext in (".png", ".jpg", ".jpeg", ".webp") else ".png" if im.mode == "RGBA" else ".jpg"
    out = tmp(ext)
    if ext in (".jpg", ".jpeg") and im.mode == "RGBA":
        from PIL import Image

        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.split()[3])
        im = flat
    im.save(out, quality=quality) if ext != ".png" else im.save(out, optimize=im.width * im.height < 4_000_000)
    return out


def ratio(v):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[:x/]\s*(\d+(?:\.\d+)?)\s*", str(v))
    return float(m[1]) / float(m[2]) if m else {"square": 1, "portrait": 0.8, "story": 9 / 16, "wide": 16 / 9}.get(str(v).lower()) or num(v)


def _wh(w, h, s):
    """Target size from width/height/percent/max."""
    if s.get("percent"):
        k = num(s["percent"]) / 100
        return round(w * k), round(h * k)
    if s.get("max"):
        k = min(1, num(s["max"]) / max(w, h))
        return round(w * k), round(h * k)
    nw, nh = num(s.get("width")), num(s.get("height"))
    if not nw and not nh:
        raise Oops("give width, height, percent or max")
    return round(nw or w * nh / h), round(nh or h * nw / w)


def img_resize(p, s):
    from PIL import Image, ImageOps

    im = open_image(p)
    size = _wh(im.width, im.height, s)
    if s.get("width") and s.get("height") and not s.get("stretch"):
        return save_image(ImageOps.fit(im, size, Image.LANCZOS), p)       # fills the size, trims the overflow
    return save_image(im.resize(size, Image.LANCZOS), p)


def img_crop(p, s):
    im = open_image(p)
    if s.get("box"):
        box = [num(v) for v in s["box"]]
        if max(box) <= 1:
            box = [box[0] * im.width, box[1] * im.height, box[2] * im.width, box[3] * im.height]
    else:
        r = ratio(s.get("aspect") or "1:1")
        w, h = (im.width, im.width / r) if im.width / im.height < r else (im.height * r, im.height)
        x, y = _place(s.get("position", "center"), im.width, im.height, w, h, 0)
        box = [x, y, x + w, y + h]
    box = [max(0, round(box[0])), max(0, round(box[1])), min(im.width, round(box[2])), min(im.height, round(box[3]))]
    if box[2] <= box[0] or box[3] <= box[1]:
        raise Oops(f"that crop is empty; the picture is {im.width}x{im.height} and box is [left, top, right, bottom]")
    return save_image(im.crop(box), p)


def img_pad(p, s):
    from PIL import Image, ImageFilter, ImageOps

    im = open_image(p)
    if s.get("aspect"):
        r = ratio(s["aspect"])
        W, H = (round(im.height * r), im.height) if im.width / im.height < r else (im.width, round(im.width / r))
    else:
        b = round(num(s.get("border"), 40))
        W, H = im.width + 2 * b, im.height + 2 * b
    if str(s.get("color")).lower() == "blur":
        back = ImageOps.fit(im.convert("RGB"), (W, H)).filter(ImageFilter.GaussianBlur(max(W, H) / 40))
    else:
        back = Image.new("RGB", (W, H), color(s.get("color"), "#ffffff"))
    back.paste(im, ((W - im.width) // 2, (H - im.height) // 2), im if im.mode == "RGBA" else None)
    return save_image(back, p)


def img_text(p, s):
    from PIL import Image, ImageDraw, ImageFont

    im = open_image(p).convert("RGBA")
    text = str(s.get("text") or "")
    if not text:
        raise Oops("text is empty")
    size = int(num(s.get("size")) or im.height * 0.06)
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    while True:
        f = ImageFont.truetype(font_file(s.get("font", "sans"), s.get("bold", True), False, text), size)
        l, t, r, b = d.multiline_textbbox((0, 0), text, font=f, spacing=size * .25)
        if r - l <= im.width * 0.92 or size < 10:
            break
        size = int(size * 0.92)
    x, y = (num(s["x"]), num(s.get("y"), 0)) if s.get("x") is not None else _place(s.get("position", "bottom center"), im.width, im.height, r - l, b - t, im.height * 0.045)
    a = round(255 * num(s.get("opacity"), 1))
    if s.get("background"):
        q = size * 0.35
        d.rounded_rectangle([x - q, y - q, x + r - l + q, y + b - t + q], q * .7, fill=(*color(s["background"]), a))
    fill = color(s.get("color"), "#ffffff")
    edge = {} if s.get("background") or s.get("outline") is False else {"stroke_width": max(1, size // 18), "stroke_fill": (*((0, 0, 0) if sum(fill) > 380 else (255, 255, 255)), a)}
    d.multiline_text((x - l, y - t), text, font=f, fill=(*fill, a), align="center", spacing=size * .25, **edge)
    return save_image(Image.alpha_composite(im, layer), p)


def img_overlay(p, s):
    from PIL import Image

    im, top = open_image(p).convert("RGBA"), open_image(extra(s, "image")).convert("RGBA")
    w = num(s.get("width")) or im.width * num(s.get("scale"), 0.2)
    top = top.resize((max(1, round(w)), max(1, round(w * top.height / top.width))), Image.LANCZOS)
    if s.get("opacity") is not None:
        top.putalpha(top.split()[3].point(lambda v: int(v * num(s["opacity"]))))
    x, y = (num(s["x"]), num(s.get("y"), 0)) if s.get("x") is not None else _place(s.get("position"), im.width, im.height, top.width, top.height, im.width * .03)
    im.alpha_composite(top, (max(0, round(x)), max(0, round(y)))) if x >= 0 and y >= 0 else im.paste(top, (round(x), round(y)), top)
    return save_image(im, p)


def img_adjust(p, s):
    from PIL import ImageEnhance, ImageFilter, ImageOps

    im = open_image(p)
    alpha = im.split()[3] if im.mode == "RGBA" else None
    rgb = im.convert("RGB")
    if s.get("auto"):
        rgb = ImageOps.autocontrast(rgb, cutoff=0.5)
    for key, cls in (("brightness", ImageEnhance.Brightness), ("contrast", ImageEnhance.Contrast), ("saturation", ImageEnhance.Color), ("sharpness", ImageEnhance.Sharpness)):
        if s.get(key) is not None:
            v = num(s[key])
            rgb = cls(rgb).enhance(v if v <= 5 else v / 100)
    if s.get("grayscale"):
        rgb = ImageOps.grayscale(rgb).convert("RGB")
    if s.get("blur"):
        rgb = rgb.filter(ImageFilter.GaussianBlur(num(s["blur"])))
    if alpha:
        rgb.putalpha(alpha)
    return save_image(rgb, p)


def img_blur_area(p, s):
    from PIL import ImageFilter

    im = open_image(p)
    for box in s.get("boxes") or [s.get("box")]:
        if not box:
            raise Oops("give box: [left, top, right, bottom] in pixels or fractions of 1")
        box = [num(v) for v in box]
        if max(box) <= 1:
            box = [box[0] * im.width, box[1] * im.height, box[2] * im.width, box[3] * im.height]
        box = [round(v) for v in box]
        part = im.crop(box)
        part = part.resize((max(1, part.width // 24), max(1, part.height // 24))).resize(part.size) if s.get("pixelate") else part.filter(ImageFilter.GaussianBlur(max(part.size) / 12))
        im.paste(part, box[:2])
    return save_image(im, p)


def img_rotate(p, s):
    im = open_image(p)
    deg = num(s.get("degrees"), 90)
    if s.get("flip"):
        from PIL import ImageOps

        return save_image(ImageOps.mirror(im) if str(s["flip"]).startswith("h") else ImageOps.flip(im), p)
    return save_image(im.rotate(-deg, expand=True, fillcolor=None if im.mode == "RGBA" or deg % 90 == 0 else "white"), p)


def img_round(p, s):
    from PIL import Image, ImageDraw, ImageOps

    im = open_image(p).convert("RGBA")
    if s.get("circle"):
        side = min(im.size)
        im = ImageOps.fit(im, (side, side))
    r = min(im.size) / 2 if s.get("circle") else num(s.get("radius"), min(im.size) * .08)
    m = Image.new("L", (im.width * 2, im.height * 2), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, m.width - 1, m.height - 1], r * 2, fill=255)
    im.putalpha(m.resize(im.size, Image.LANCZOS))
    return save_image(im, "x.png")


def img_compress(p, s):
    from PIL import Image

    im, target = open_image(p), num(s.get("max_kb")) or num(s.get("max_mb"), 0) * 1024 or 300
    ext = Path(p).suffix.lower() if im.mode == "RGBA" and Path(p).suffix.lower() in (".png", ".webp") else ".jpg"
    before, im0, k = Path(p).stat().st_size, im, 1.0
    if before <= target * 1024 and not s.get("to"):
        NOTES.append(f"already {_size(before)}, under the limit")
        return p
    for _ in range(14):
        lo, hi, best = 30, 92, None
        if ext == ".png":
            best = tmp(".png")
            im.quantize(256, method=Image.Quantize.FASTOCTREE).save(best, optimize=True)
            best = best if best.stat().st_size <= target * 1024 else None
        else:
            while lo <= hi:
                q = (lo + hi) // 2
                made = save_image(im, "x" + ext, q)
                if made.stat().st_size <= target * 1024:
                    best, lo = made, q + 1
                else:
                    hi = q - 1
        if best:
            NOTES.append(f"size {_size(before)} -> {_size(best.stat().st_size)}" + (f", now {im.width}x{im.height}" if k < 1 else ""))
            return best
        k *= 0.8
        im = im0.resize((max(1, round(im0.width * k)), max(1, round(im0.height * k))), Image.LANCZOS)
    raise Oops("could not make it that small")


def img_collage(files, s):
    from PIL import Image, ImageOps

    ims = [open_image(f).convert("RGB") for f in files]
    cols = int(num(s.get("columns")) or (len(ims) if len(ims) <= 3 else 2 if len(ims) == 4 else 3))
    gap, bg = round(num(s.get("gap"), 16)), color(s.get("color"), "#ffffff")
    if cols >= len(ims) and not s.get("aspect"):                      # one row, equal heights, nothing cropped
        h = min(1400, max(i.height for i in ims))
        ims = [i.resize((round(i.width * h / i.height), h), Image.LANCZOS) for i in ims]
        out = Image.new("RGB", (sum(i.width for i in ims) + gap * (len(ims) + 1), h + 2 * gap), bg)
        x = gap
        for i in ims:
            out.paste(i, (x, gap))
            x += i.width + gap
        return save_image(out, files[0])
    cw = 900 if cols <= 2 else 640
    ch = round(cw / ratio(s.get("aspect") or "1:1"))
    rows = -(-len(ims) // cols)
    out = Image.new("RGB", (cols * cw + gap * (cols + 1), rows * ch + gap * (rows + 1)), bg)
    for n, i in enumerate(ims):
        out.paste(ImageOps.fit(i, (cw, ch), Image.LANCZOS), (gap + n % cols * (cw + gap), gap + n // cols * (ch + gap)))
    return save_image(out, files[0])


MODELS = (Path("/usr/share/aanya/models"), Path.home() / ".aanya/models")


def img_cutout(p, s):
    """The subject on a clear (or given) background. Pixels are never redrawn."""
    import numpy as np
    from PIL import Image, ImageOps

    if str(s.get("background") or "").strip().lower() in ("transparent", "none", "clear", "no", "remove"):
        s = {k: v for k, v in s.items() if k != "background"}
    done = open_image(p)
    if done.mode == "RGBA" and done.split()[3].getextrema()[0] < 8:      # already cut out: only the backdrop is new
        return _finish_cutout(done, p, s)
    order = ["cutout-small.onnx", "cutout.onnx"] if s.get("light") else ["cutout.onnx", "cutout-small.onnx"]
    path = next((d / n for n in order for d in MODELS if (d / n).exists()), None)
    if not path:
        raise Oops("background removal is not installed here")
    small = path.name == "cutout-small.onnx"
    if small:
        NOTES.append("done with the quicker cutout because the server is busy: loose hair and small jewellery may be clipped. Look at it, and if they care about the edges run it once more in a few minutes")
    import onnxruntime as ort

    opt = ort.SessionOptions()
    opt.intra_op_num_threads = min(4, os.cpu_count() or 2)
    opt.enable_cpu_mem_arena = False
    sess = ort.InferenceSession(str(path), opt, providers=["CPUExecutionProvider"])
    im = open_image(p).convert("RGB")
    node = sess.get_inputs()[0]
    side = node.shape[2] if isinstance(node.shape[2], int) else 1024
    x = np.asarray(im.resize((side, side), Image.LANCZOS), dtype=np.float32) / 255
    x = (x - 0.5 if small else (x - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]).astype(np.float32).transpose(2, 0, 1)[None]
    y = sess.run(None, {node.name: x})[0].squeeze()
    if y.min() < 0 or y.max() > 1:
        y = 1 / (1 + np.exp(-y))
    y = (y - y.min()) / max(1e-6, y.max() - y.min())
    mask = Image.fromarray((y * 255).astype("uint8")).resize(im.size, Image.LANCZOS)
    if np.asarray(mask).mean() < 2:
        raise Oops("no clear subject was found in this picture")
    cut = im.convert("RGBA")
    cut.putalpha(mask)
    return _finish_cutout(cut, p, s)


def _finish_cutout(cut, p, s):
    from PIL import Image, ImageOps

    im = cut
    if s.get("background"):
        bg = s["background"]
        try:
            back = Image.new("RGBA", im.size, (*color(bg), 255))
        except Oops:
            back = ImageOps.fit(open_image(extra(s, "background")).convert("RGBA"), im.size, Image.LANCZOS)
        back.alpha_composite(cut)
        return save_image(back.convert("RGB"), p)
    if s.get("trim"):
        cut = cut.crop(cut.split()[3].point(lambda v: 255 if v > 12 else 0).getbbox())
    return save_image(cut, "x.png")


def img_pdf(files, s):
    out = tmp(".pdf")
    from PIL import Image

    ims = []
    for f in files:
        im = open_image(f)
        if im.mode != "RGB":
            flat = Image.new("RGB", im.size, "white")
            flat.paste(im, mask=im.split()[3] if im.mode == "RGBA" else None)
            im = flat
        im.thumbnail((2400, 2400))
        if str(s.get("page", "a4")).lower() == "a4":
            A = (1240, 1754) if im.height >= im.width else (1754, 1240)
            m = round(num(s.get("margin"), 60))
            k = min((A[0] - 2 * m) / im.width, (A[1] - 2 * m) / im.height)
            im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
            sheet = Image.new("RGB", A, "white")
            sheet.paste(im, ((A[0] - im.width) // 2, (A[1] - im.height) // 2))
            im = sheet
        ims.append(im)
    ims[0].save(out, "PDF", save_all=True, append_images=ims[1:], resolution=150, quality=88)
    return out


# -------------------------------------------------------- video, audio

SAFE = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,avi,mp3,wav,aac,ogg,flac,gif,image2,png_pipe,jpeg_pipe,webp_pipe,mjpeg,concat,srt,ass"]
ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]


def probe(p):
    d = json.loads(run(["ffprobe", "-v", "error", *SAFE, "-show_streams", "-show_format", "-of", "json", p]))
    v = next((x for x in d["streams"] if x["codec_type"] == "video" and not x.get("disposition", {}).get("attached_pic")), None)
    a = next((x for x in d["streams"] if x["codec_type"] == "audio"), None)
    w, h = (int(v["width"]), int(v["height"])) if v else (0, 0)
    rot = 0
    for sd in (v or {}).get("side_data_list", []):
        rot = int(sd.get("rotation", 0)) or rot
    if abs(rot) % 180 == 90:
        w, h = h, w
    fps = (v or {}).get("avg_frame_rate", "30/1").split("/")
    return dict(dur=float(d["format"].get("duration") or 0), w=w, h=h, video=bool(v), audio=bool(a), fps=float(fps[0]) / float(fps[1] or 1) if float(fps[1] or 0) else 30.0)


def ff(inputs, args, suffix=".mp4", stem="f"):
    out = tmp(suffix, stem)
    argv = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
    for i in inputs:
        argv += [*SAFE, *(i if isinstance(i, list) else ["-i", i])]
    run([*argv, *args, "-threads", "3", out], 280)
    return out


def _vsuffix(p):
    return ".mp4" if kind(p) == "video" else Path(p).suffix.lower()


def _acodec(suffix):
    return {".mp3": ["-c:a", "libmp3lame", "-q:a", "2"], ".wav": [], ".flac": [], ".ogg": ["-c:a", "libvorbis"], ".opus": ["-c:a", "libopus"]}.get(suffix, ["-c:a", "aac", "-b:a", "192k"])


def _enc(p):
    return ENC if kind(p) == "video" else _acodec(Path(p).suffix.lower())


def av_trim(p, s):
    i = probe(p)
    a = secs(s.get("start"), 0.0)
    b = secs(s.get("end")) if s.get("end") not in (None, "", "end") else a + secs(s["length"]) if s.get("length") else i["dur"]
    if a < 0:
        a = i["dur"] + a
    if b <= a or a >= i["dur"]:
        raise Oops(f"nothing is left between {a:g}s and {b:g}s; it is {i['dur']:.1f}s long")
    return ff([["-ss", f"{a:.3f}", "-i", p]], ["-t", f"{min(b, i['dur']) - a:.3f}", *_enc(p)], _vsuffix(p))


def av_cut(p, s):
    """Take a piece out of the middle and close the gap."""
    i = probe(p)
    a, b = secs(s.get("start"), 0.0), secs(s.get("end"), i["dur"])
    parts = [x for x in ((0, a), (b, i["dur"])) if x[1] - x[0] > 0.05]
    if not parts:
        raise Oops("that would remove everything")
    return join([av_trim(p, {"start": x, "end": y}) for x, y in parts], {})


def join(files, s):
    if len(files) == 1:
        return files[0]
    infos = [probe(f) for f in files]
    if not any(i["video"] for i in infos):
        n = len(files)
        return ff(files, ["-filter_complex", "".join(f"[{k}:a]aresample=44100[a{k}];" for k in range(n)) + "".join(f"[a{k}]" for k in range(n)) + f"concat=n={n}:v=0:a=1[a]", "-map", "[a]", *_acodec(Path(files[0]).suffix.lower())], Path(files[0]).suffix.lower())
    W, H = infos[0]["w"] // 2 * 2, infos[0]["h"] // 2 * 2
    fps = min(60, round(infos[0]["fps"]) or 30)
    fade = num(s.get("crossfade"), 0)
    fc, inputs = "", list(files)
    for k, i in enumerate(infos):
        fc += f"[{k}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p,settb=AVTB[v{k}];"
        fc += f"[{k}:a]aresample=44100,aformat=channel_layouts=stereo[a{k}];" if i["audio"] else f"anullsrc=r=44100:cl=stereo,atrim=0:{i['dur']:.3f}[a{k}];"
    n = len(files)
    if fade:
        v, a, at = "v0", "a0", infos[0]["dur"]
        for k in range(1, n):
            at -= fade
            fc += f"[{v}][v{k}]xfade=transition=fade:duration={fade}:offset={at:.3f}[x{k}];[{a}][a{k}]acrossfade=d={fade}[y{k}];"
            v, a, at = f"x{k}", f"y{k}", at + infos[k]["dur"]
        fc = fc.rstrip(";")
        return ff(inputs, ["-filter_complex", fc, "-map", f"[{v}]", "-map", f"[{a}]", *ENC])
    fc += "".join(f"[v{k}][a{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"
    return ff(inputs, ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", *ENC])


def vf(p, chain, extra_args=()):
    return ff([p], ["-vf", chain, *extra_args, *ENC])


def av_resize(p, s):
    i = probe(p)
    w, h = _wh(i["w"], i["h"], s)
    return vf(p, f"scale={w // 2 * 2}:{h // 2 * 2}:flags=lanczos")


def av_aspect(p, s):
    i, r = probe(p), ratio(s.get("aspect") or "9:16")
    fit = str(s.get("fit") or "blur").lower()
    H = min(1920, max(i["w"], i["h"])) if r < 1 else min(1080, max(720, min(i["w"], i["h"])))
    W, H = round(H * r) // 2 * 2, H // 2 * 2
    if fit == "crop":
        return vf(p, f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1")
    if fit == "blur":
        bw, bh = max(16, W // 8 * 2), max(16, H // 8 * 2)
        soft = max(1, min(12, min(bw, bh) // 8))          # ffmpeg refuses a blur wider than the (halved) colour planes
        return vf(p, f"split[a][b];[a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur={soft}:2,scale={W}:{H}[bg];"
                     f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    c = "0x%02x%02x%02x" % color(s.get("color"), "#000000")
    return vf(p, f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:{c},setsar=1")


def av_crop(p, s):
    i = probe(p)
    box = [num(v) for v in s.get("box") or []]
    if len(box) != 4:
        return av_aspect(p, {"aspect": s.get("aspect"), "fit": "crop"})
    if max(box) <= 1:
        box = [box[0] * i["w"], box[1] * i["h"], box[2] * i["w"], box[3] * i["h"]]
    return vf(p, f"crop={int(box[2] - box[0]) // 2 * 2}:{int(box[3] - box[1]) // 2 * 2}:{int(box[0])}:{int(box[1])}")


def av_speed(p, s):
    k = num(s.get("factor") or s.get("speed"), 1)
    if not 0.25 <= k <= 10:
        raise Oops("speed must be between 0.25 and 10")
    tempo, left = [], k
    while left > 2:
        tempo, left = tempo + ["atempo=2"], left / 2
    while left < 0.5:
        tempo, left = tempo + ["atempo=0.5"], left / 0.5
    tempo.append(f"atempo={left:.4f}")
    i = probe(p)
    args = []
    if i["video"]:
        args += ["-vf", f"setpts=PTS/{k}"]
    if i["audio"]:
        args += ["-af", ",".join(tempo)]
    return ff([p], [*args, *_enc(p)], _vsuffix(p))


def av_compress(p, s):
    i, before = probe(p), Path(p).stat().st_size
    target = num(s.get("max_mb")) or num(s.get("max_kb"), 0) / 1024
    if target and before <= target * 1048576:
        NOTES.append(f"already {_size(before)}, under the limit")
        return p
    if kind(p) == "audio":
        rate = max(24, min(128, int(target * 8192 / i["dur"] * .95))) if target else 64
        out = ff([p], ["-c:a", "libmp3lame", "-b:a", f"{rate}k"], ".mp3")
    elif not target:
        side = 1280
        out = ff([p], ["-vf", f"scale='min({side},iw)':-2" if i["w"] >= i["h"] else f"scale=-2:'min({side},ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"])
        if out.stat().st_size >= before:
            NOTES.append("it was already compact; left as it is")
            return p
    else:
        total = target * 8192 * 0.94 / i["dur"]                       # kbit/s that fit
        audio = 0 if not i["audio"] else 96 if total > 500 else 48
        video = total - audio
        if video < 60:
            raise Oops(f"{target:g} MB is too small for {i['dur']:.0f}s of video; shorten it or allow more")
        side = 1920 if video > 2500 else 1280 if video > 900 else 854 if video > 350 else 640
        scale = f"scale='trunc(min(1,{side}/max(iw,ih))*iw/2)*2':'trunc(min(1,{side}/max(iw,ih))*ih/2)*2'"
        out = ff([p], ["-vf", scale, "-c:v", "libx264", "-preset", "faster", "-b:v", f"{video:.0f}k", "-maxrate", f"{video * 1.15:.0f}k", "-bufsize", f"{video * 1.5:.0f}k", "-pix_fmt", "yuv420p",
                       *(["-c:a", "aac", "-b:a", f"{audio}k"] if audio else ["-an"]), "-movflags", "+faststart"])
    NOTES.append(f"size {_size(before)} -> {_size(out.stat().st_size)}")
    return out


def av_text(p, s):
    i, text = probe(p), str(s.get("text") or "")
    if not text:
        raise Oops("text is empty")
    from PIL import Image

    # Drawn by Pillow and laid over, so Hindi, Gujarati and line breaks come out right.
    card = tmp(".png")
    Image.new("RGBA", (i["w"], i["h"]), (0, 0, 0, 0)).save(card)
    layer = img_text(card, {**s, "size": num(s.get("size")) or min(i["w"], i["h"]) * 0.07})
    a, b = secs(s.get("start"), 0.0), secs(s.get("end"), i["dur"])
    return ff([p, layer], ["-filter_complex", f"[0:v][1:v]overlay=0:0:enable='between(t,{a},{b})'[v]", "-map", "[v]", "-map", "0:a?", *ENC])


def av_captions(p, s):
    """Several timed lines at once: [{"text","start","end"}]."""
    lines = s.get("lines") or []
    if not lines:
        raise Oops('give "lines": [{"text": "...", "start": 0, "end": 3}]')
    i = probe(p)
    ass = tmp(".ass")
    stamp = lambda t: "%d:%02d:%05.2f" % (t // 3600, t % 3600 // 60, t % 60)
    size = num(s.get("size")) or min(i["w"], i["h"]) * 0.065
    body = "".join(f"Dialogue: 0,{stamp(secs(x.get('start'), 0))},{stamp(secs(x.get('end'), i['dur']))},D,,0,0,0,,{str(x.get('text', '')).replace(chr(10), chr(92) + 'N').replace('{', '(').replace('}', ')')}\n" for x in lines)
    ass.write_text(f"[Script Info]\nPlayResX: {i['w']}\nPlayResY: {i['h']}\n[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,OutlineColour,Bold,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV\n"
                   f"Style: D,Noto Sans,{size:.0f},&H00FFFFFF,&H00000000,1,1,{max(2, size / 14):.1f},0,{8 if 'top' in str(s.get('position')) else 2},40,40,{i['h'] * 0.07:.0f}\n"
                   f"[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n{body}", encoding="utf-8")
    return vf(p, f"ass={ass}")


def av_overlay(p, s):
    i = probe(p)
    w = round(num(s.get("width")) or i["w"] * num(s.get("scale"), 0.18)) // 2 * 2
    pos, m = str(s.get("position") or "top right").lower(), round(i["w"] * .03)
    x = m if "left" in pos else f"W-w-{m}" if "right" in pos else "(W-w)/2"
    y = m if "top" in pos else f"H-h-{m}" if "bottom" in pos else "(H-h)/2"
    a, b = secs(s.get("start"), 0.0), secs(s.get("end"), i["dur"])
    return ff([p, extra(s, "image")], ["-filter_complex", f"[1:v]scale={w}:-1,format=rgba,colorchannelmixer=aa={num(s.get('opacity'), 1)}[o];[0:v][o]overlay={x}:{y}:enable='between(t,{a},{b})'[v]", "-map", "[v]", "-map", "0:a?", *ENC])


def av_audio(p, s):
    """Music or a voice track: replaces the sound, or with keep=true sits under it."""
    i, track = probe(p), extra(s, "audio")
    vol = num(s.get("volume"), 0.25 if s.get("keep") else 1)
    vol = vol / 100 if vol > 5 else vol
    end = f",afade=t=out:st={max(0, i['dur'] - 1.5):.2f}:d=1.5"
    music = f"[1:a]volume={vol},aresample=44100,atrim=0:{i['dur']:.3f}{end}[m]"
    if s.get("keep") and i["audio"]:
        fc = music + ";[0:a]aresample=44100[o];[o][m]amix=inputs=2:duration=first:normalize=0[a]"
    else:
        fc = music.replace("[m]", "[a]")
    return ff([p, ["-stream_loop", "-1", "-i", track]], ["-filter_complex", fc, "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-t", f"{i['dur']:.3f}", "-movflags", "+faststart"])


def av_mute(p, s):
    return ff([p], ["-an", "-c:v", "copy", "-movflags", "+faststart"])


def av_extract(p, s):
    if not probe(p)["audio"]:
        raise Oops("this video has no sound")
    ext = "." + str(s.get("to") or "mp3").lower().lstrip(".")
    return ff([p], ["-vn", *_acodec(ext)], ext)


def av_volume(p, s):
    v = num(s.get("volume"), 1)
    chain = "loudnorm=I=-16:TP=-1.5" if s.get("normalize") else f"volume={v / 100 if v > 10 else v}"
    return ff([p], ["-af", chain, *(["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"] if kind(p) == "video" else _enc(p))], _vsuffix(p))


def av_fade(p, s):
    i, d = probe(p), num(s.get("seconds"), 1)
    args = ["-vf", f"fade=t=in:st=0:d={d},fade=t=out:st={max(0, i['dur'] - d):.2f}:d={d}"] if i["video"] else []
    if i["audio"]:
        args += ["-af", f"afade=t=in:st=0:d={d},afade=t=out:st={max(0, i['dur'] - d):.2f}:d={d}"]
    return ff([p], [*args, *_enc(p)], _vsuffix(p))


def av_rotate(p, s):
    if s.get("flip"):
        return vf(p, "hflip" if str(s["flip"]).startswith("h") else "vflip")
    d = int(num(s.get("degrees"), 90)) % 360
    return vf(p, {90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2"}.get(d) or f"rotate={d}*PI/180")


def av_adjust(p, s):
    def g(k, d=1.0):
        v = num(s.get(k), d)
        return v if v <= 5 else v / 100

    if s.get("grayscale"):
        return vf(p, "hue=s=0")
    return vf(p, f"eq=brightness={(g('brightness') - 1) * .5:.3f}:contrast={g('contrast'):.3f}:saturation={g('saturation'):.3f}")


def av_reverse(p, s):
    if probe(p)["dur"] > 60:
        raise Oops("reversing is limited to 60 seconds; trim it first")
    return ff([p], ["-vf", "reverse", "-af", "areverse", *ENC]) if probe(p)["audio"] else vf(p, "reverse")


def av_gif(p, s):
    w = round(num(s.get("width"), 480))
    return ff([["-ss", str(secs(s.get("start"), 0.0)), "-t", str(min(20, secs(s.get("length"), 6.0))), "-i", p]],
              ["-filter_complex", f"fps={num(s.get('fps'), 12)},scale='min({w},iw)':-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];[b][p]paletteuse=dither=bayer"], ".gif")


def av_frame(p, s):
    times = s.get("times") or [s.get("at", 0)]
    return [ff([["-ss", str(secs(t)), "-i", p]], ["-frames:v", "1", "-q:v", "2"], ".jpg", f"frame_{str(t).replace(':', '-')}") for t in times[:20]]


def slideshow(files, s):
    """Photos -> a video: each shown a few seconds with a soft change between."""
    each, r = num(s.get("seconds"), 3), ratio(s.get("aspect") or "9:16")
    W, H = (1080, round(1080 / r) // 2 * 2) if r < 1 else (round(1080 * r) // 2 * 2, 1080)
    clips = []
    from PIL import Image, ImageFilter, ImageOps

    for f in files[:40]:
        im = open_image(f).convert("RGB")
        back = ImageOps.fit(im, (W // 8, H // 8)).filter(ImageFilter.GaussianBlur(6)).resize((W, H))
        im.thumbnail((W, H), Image.LANCZOS) if im.width > W or im.height > H else None
        k = min(W / im.width, H / im.height)
        im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
        back.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
        still = tmp(".jpg")
        back.save(still, quality=92)
        clips.append(still)
    fade = 0.6 if len(clips) > 1 else 0
    fc = "".join(f"[{k}:v]format=yuv420p,setsar=1,fps=30,settb=AVTB[v{k}];" for k in range(len(clips)))
    last, at = "v0", each
    for k in range(1, len(clips)):
        fc += f"[{last}][v{k}]xfade=transition=fade:duration={fade}:offset={at - fade:.3f}[x{k}];"
        last, at = f"x{k}", at + each - fade
    return ff([["-loop", "1", "-t", f"{each}", "-i", c] for c in clips], ["-filter_complex", fc.rstrip(";"), "-map", f"[{last}]", *ENC])


# ------------------------------------------------------------- shared

def _size(n):
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, n // 1024)} KB"


def extra(s, key):
    """A second file named in a step (a logo, a song): a path, or the number of one of `files`."""
    v = s.get(key)
    if v in (None, ""):
        raise Oops(f"say which file to use as `{key}`")
    if str(v).isdigit() and 1 <= int(v) <= len(BASE_FILES):
        return Path(BASE_FILES[int(v) - 1])
    p = Path(str(v))
    if not p.is_file():
        raise Oops(f"no file at {v}")
    return p


def convert(p, s):
    to = str(s.get("to") or "").lower().lstrip(".").replace("jpeg", "jpg")
    if not to:
        raise Oops('say what to convert to: "to": "pdf"')
    k, ext = kind(p), Path(p).suffix.lower()
    if "." + to == ext:
        return p
    if k == "pdf":
        if to in ("png", "jpg", "webp"):
            return pdf_images(p, s)
        if to == "txt":
            out = tmp(".txt")
            out.write_text("\n\n".join(pg.extract_text() or "" for pg in _reader(p).pages), encoding="utf-8")
            return out
        if to == "docx":
            NOTES.append("a PDF turned into Word keeps the words and rough layout, not a perfect copy")
            return _soffice(p, "docx", "writer_pdf_import")
        raise Oops(f"a PDF can become docx, txt, png or jpg, not {to}")
    if k == "image":
        if to == "pdf":
            return img_pdf([p], s)
        if "." + to not in IMG:
            raise Oops(f"a picture can't become {to}")
        out = tmp("." + to)
        im = open_image(p)
        if to in ("jpg", "bmp"):
            return save_image(im, "x.jpg") if to == "jpg" else (im.convert("RGB").save(out), out)[1]
        im.save(out)
        return out
    if k == "video":
        if to == "gif":
            return av_gif(p, s)
        if "." + to in AUD:
            return av_extract(p, {"to": to})
        if to == "webm":
            return ff([p], ["-c:v", "libvpx-vp9", "-crf", "34", "-b:v", "0", "-deadline", "realtime", "-cpu-used", "6", "-c:a", "libopus"], ".webm")
        return ff([p], ENC, "." + to)
    if k == "audio":
        return ff([p], _acodec("." + to), "." + to)
    return _soffice(p, {"csv": "csv:Text - txt - csv (StarCalc):44,34,76", "txt": "txt:Text (encoded):UTF8"}.get(to, to))


def info(files, s):
    """What is in each file, with exact words, sizes and field names."""
    for p in files:
        k, head = kind(p), f"{Path(p).name} ({_size(Path(p).stat().st_size)}): "
        if k == "pdf":
            r = _reader(p)
            head += f"{len(r.pages)} pages, {float(r.pages[0].cropbox.width):.0f}x{float(r.pages[0].cropbox.height):.0f} points"
            fields = r.get_fields() or {}
            if fields:
                head += "\nfields: " + ", ".join(f"{n}={v.get('/V', '')!s}" for n, v in list(fields.items())[:80])
            for i in pages(s.get("pages"), len(r.pages))[:12]:
                head += f"\n--- page {i + 1}\n" + (r.pages[i].extract_text() or "(no text: a scan or picture)")[:3500]
        elif k == "image":
            im = open_image(p)
            head += f"{im.width}x{im.height}" + (", has transparency" if im.mode == "RGBA" else "")
        elif k in ("video", "audio"):
            i = probe(p)
            head += f"{i['dur']:.1f}s" + (f", {i['w']}x{i['h']}, {i['fps']:.0f} fps" if i["video"] else "") + ("" if i["audio"] else ", no sound")
        elif k == "xlsx":
            from openpyxl import load_workbook

            for ws in load_workbook(p).worksheets[:8]:
                head += f"\n--- sheet {ws.title} ({ws.max_row} rows, {len(ws._charts)} charts)"
                for row in ws.iter_rows(max_row=60):
                    cells = [f"{c.coordinate}={c.value}" for c in row if c.value is not None]
                    head += "\n" + " | ".join(cells) if cells else ""
        elif k == "pptx":
            from pptx import Presentation

            for n, sl in enumerate(Presentation(str(p)).slides, 1):
                head += f"\n--- slide {n}"
                for sh in sl.shapes:
                    if sh.has_text_frame:
                        head += "".join("\n" + q.text for q in sh.text_frame.paragraphs if q.text.strip())
        elif k == "docx":
            from docx import Document

            d = Document(str(p))
            head += "\n" + "\n".join(q.text for q in d.paragraphs if q.text.strip())
            for t in d.tables:
                head += "\n" + "\n".join(" | ".join(c.text for c in r.cells) for r in t.rows)
        TEXT.append(head.replace("f" + Path(p).suffix, "now", 1)[:14000] if Path(p).stem == "f" else head[:14000])
    return files


ONE = {
    "pdf": {"replace_text": pdf_replace, "redact": lambda p, s: pdf_replace(p, s, True), "keep_pages": pdf_pages, "delete_pages": pdf_delete, "split": pdf_split, "rotate": pdf_rotate,
            "add_text": pdf_text, "text": pdf_text, "add_image": pdf_image, "overlay": pdf_image, "watermark": pdf_watermark, "page_numbers": pdf_numbers, "fill_form": pdf_form, "protect": pdf_protect, "unlock": pdf_unlock, "compress": pdf_compress, "preview_pages": pdf_preview},
    "image": {"resize": img_resize, "crop": img_crop, "pad": img_pad, "text": img_text, "add_text": img_text, "overlay": img_overlay, "add_image": img_overlay, "adjust": img_adjust, "blur_area": img_blur_area,
              "rotate": img_rotate, "round": img_round, "compress": img_compress, "remove_background": img_cutout,
              "watermark": lambda p, s: img_text(p, {"opacity": .45, "position": "center", **s})},
    "video": {"trim": av_trim, "cut_out": av_cut, "resize": av_resize, "aspect": av_aspect, "crop": av_crop, "pad": lambda p, s: av_aspect(p, {"fit": "blur" if str(s.get("color")).lower() == "blur" else "pad", **s}), "speed": av_speed, "compress": av_compress, "text": av_text, "add_text": av_text,
              "captions": av_captions, "overlay": av_overlay, "add_image": av_overlay, "watermark": lambda p, s: av_text(p, {"opacity": .5, "position": "bottom right", **s}), "add_audio": av_audio, "mute": av_mute, "extract_audio": av_extract, "volume": av_volume,
              "fade": av_fade, "rotate": av_rotate, "adjust": av_adjust, "reverse": av_reverse, "gif": av_gif, "frame": av_frame},
    "audio": {"trim": av_trim, "cut_out": av_cut, "speed": av_speed, "compress": av_compress, "volume": av_volume, "fade": av_fade},
    "docx": {"replace_text": office_replace},
    "pptx": {"replace_text": office_replace, "keep_pages": pptx_slides, "delete_pages": lambda p, s: pptx_slides(p, s, True)},
    "xlsx": {"replace_text": office_replace, "set_cells": xlsx_cells},
}


def merge(files, s):
    kinds = {kind(f) for f in files}
    if kinds <= {"video"} or kinds <= {"audio"}:
        return join(files, s)
    from pypdf import PdfWriter

    w = PdfWriter()
    for f in files:
        k = kind(f)
        w.append(_reader(f if k == "pdf" else img_pdf([f], s) if k == "image" else _soffice(f, "pdf")))
    return _save(w)


def apply(files, s):
    do = str(s.get("do") or "").strip().lower().replace("-", "_").replace(" ", "_")
    do = {"join": "merge", "concat": "merge", "merge_pdf": "merge", "cutout": "remove_background", "replace": "replace_text", "edit_text": "replace_text", "remove_pages": "delete_pages", "extract_pages": "keep_pages", "reorder": "keep_pages", "pages": "keep_pages",
          "filter": "adjust", "grayscale": "adjust", "sign": "add_image", "signature": "add_image", "caption": "text", "music": "add_audio", "read": "info", "thumbnail": "frame", "password": "protect", "border": "pad", "circle": "round"}.get(do, do)
    if do == "info":
        return info(files, s)
    if do == "merge":
        return [merge(files, s)]
    if do == "collage":
        return [img_collage(files, s)]
    if do == "slideshow":
        return [slideshow(files, s)]
    if do == "convert":
        if str(s.get("to")).lower().lstrip(".") == "pdf" and len(files) > 1 and all(kind(f) == "image" for f in files):
            return [img_pdf(files, s)]
        fn = convert
    else:
        fn = None
    out = []
    # A song or logo listed in `files` without being named in the step is the one meant.
    for key, k in (("audio", "audio"), ("image", "image")):
        if do in {"audio": ("add_audio",), "image": ("add_image", "overlay")}[key] and not s.get(key):
            spare = [f for f in BASE_FILES[1:] if kind(f) == k]
            if spare:
                s[key] = spare[0]
    # A helper file (a logo, a song) listed beside the main one is used by a step, not edited by it.
    used = {str(extra(s, k)) for k in ("image", "audio", "background") if s.get(k) and (k != "background" or Path(str(s[k])).is_file() or str(s[k]).isdigit())}
    main = [f for f in files if str(f) not in used] or files
    # Files this step means nothing to (a song beside a video being cropped) are left out of it.
    if fn is None:
        if any(kind(f) == "video" for f in main):
            main = [f for f in main if kind(f) != "audio"]
        main = [f for f in main if do in ONE.get(kind(f), {})] or main
    for f in main:
        use = fn or ONE.get(kind(f), {}).get(do)
        if use is None:
            can = sorted(ONE.get(kind(f), {}))
            raise Oops(f"can't do {do or '(nothing)'} on a {kind(f)} file. For it: {', '.join([*can, 'convert', 'merge', 'info'])}")
        made = use(Path(f), s)
        out += made if isinstance(made, list) else [made]
    return out


def main(job):
    global WORK, BASE_FILES
    out_dir = Path(job["out"])
    out_dir.mkdir(parents=True, exist_ok=True)
    WORK = Path(tempfile.mkdtemp(prefix=".edit-", dir=out_dir))
    try:
        BASE_FILES = [str(f) for f in job["files"]]
        files = [Path(f) for f in BASE_FILES]
        for s in job["steps"]:
            files = apply(files, s)
        made = [f for f in files if str(f) not in BASE_FILES]
        final = []
        for n, f in enumerate(made):
            stem = Path(job.get("name") or "").stem or (f.stem if len(made) > 1 and f.stem != "f" else Path(BASE_FILES[min(n, len(BASE_FILES) - 1)]).stem)
            if job.get("name") and len(made) > 1:
                stem += f"_{n + 1}"
            stem = re.sub(r"[^\w.\- ()]+", "_", stem).replace(" ", "_")[:100] or "file"
            dest, k = out_dir / (stem + f.suffix.lower()), 2
            while dest.exists():
                dest, k = out_dir / f"{stem}-{k}{f.suffix.lower()}", k + 1
            shutil.move(str(f), dest)
            os.chmod(dest, 0o644)
            final.append(str(dest))
        about = []
        for f in final:
            k, line = kind(f), f"{Path(f).name} {_size(os.path.getsize(f))}"
            try:
                if k == "image":
                    from PIL import Image

                    with Image.open(f) as im:
                        line += f" {im.width}x{im.height}"
                elif k in ("video", "audio"):
                    i = probe(f)
                    line += f" {i['dur']:.1f}s" + (f" {i['w']}x{i['h']}" if i["video"] else "")
                elif k == "pdf":
                    line += f" {len(_reader(f).pages)} pages" if not any(s.get("password") for s in job["steps"]) else ""
            except Exception:
                pass
            about.append(line)
        return {"files": final, "about": about, "notes": NOTES, "text": "\n\n".join(TEXT)}
    finally:
        shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    try:
        result = main(json.loads(sys.argv[1]))
    except Oops as e:
        result = {"error": str(e)}
    except subprocess.TimeoutExpired:
        result = {"error": "that took too long; do it on a shorter or smaller piece"}
    except Exception as e:  # noqa: BLE001
        result = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
    print("\n" + json.dumps(result, ensure_ascii=False))
