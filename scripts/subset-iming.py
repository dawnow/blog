#!/usr/bin/env python3
"""按当次构建实际用到的字符，生成 I.MingCP 的 6 片频次子集，并为全站 woff2 / CSS 加指纹。

用法：
    python scripts/subset-iming.py        # 按页面用字出分片，写入 public/fonts/
    python scripts/subset-iming.py --force  # 不管覆盖情况，强制重切
    python scripts/subset-iming.py --check  # 只检查覆盖情况，不改文件
    python scripts/subset-iming.py --write-static
                                          # 重切的同时，把分片与 _iming-faces.scss 写回仓库

设计要点：
  1. I.MingCP 按页面使用频次切为 6 片（I.MingCP-s0..s5.woff2）：
       - s0 专放首页用字 + 导航 + ASCII + 常用排版符号，首页冷启动只下这一片；
       - s1 放全站最高频的 500 字；
       - s2..s5 均分其余字符。
     通过精确的 CSS unicode-range，浏览器仅下载当前页实际命中的分片。
  2. 仅保留单字重（400），不再生成独立 Bold 子集（加粗由浏览器合成，体积极轻）。
  3. 快路径：先检查 static/fonts/ 里已提交的分片能否覆盖本次构建全部用字
     （且 s0 覆盖首页用字）。能覆盖则跳过 fontTools 重切，直接复用并加哈希；
     若出现新字则实时重切并原地替换主 CSS 里的 /*! iming-faces:start..end */ 区块。
  4. 哈希与缓存一致：所有 woff2 均带 8 位内容哈希，改写完主 CSS 后重算 CSS 哈希并同步回写 HTML。
"""

import glob
import hashlib
import io
import lzma
import os
import re
import shutil
import sys
from collections import Counter
from html.parser import HTMLParser

from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTFont

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(REPO, "public")
SRC_FONT = os.path.join(REPO, "fonts-src", "I.MingCP.ttf.xz")
_SRC_TTF_BYTES = None
OUT_DIR = os.path.join(PUBLIC, "fonts")
STATIC_FONTS = os.path.join(REPO, "static", "fonts")
SCSS_FACES = os.path.join(REPO, "assets", "scss", "custom", "_iming-faces.scss")

REG_SLICE_COUNT = 6
S1_SIZE = 500
REG_NAMES = tuple(f"I.MingCP-s{i}.woff2" for i in range(REG_SLICE_COUNT))

# 排版符号兜底：即使当前页面没用到也保留，避免改 captionPrefix（◎ ↔ ※）、
# 换掉 hr 的三连点（·）或日后写作引入这些符号时突然回落到系统字体。
ALWAYS = set("◎※·→←↑↓①②③④⑤℃°±×÷≠≤≥…—–‘’“”「」『』◆●○")
ASCII = {chr(c) for c in range(0x20, 0x7F)}

SKIP_TAGS = {"script", "style"}
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

HASHED_WOFF2_RE = re.compile(r"\.[0-9a-f]{8}\.woff2$")
HASHED_CSS_RE = re.compile(r"^(?P<prefix>.+?)\.(?P<digest>[0-9a-f]{8,64})\.css$")
FACES_BLOCK_RE = re.compile(r"/\*!\s*iming-faces:start\s*\*/.*?/\*!\s*iming-faces:end\s*\*/", re.S)


class PageCharCollector(HTMLParser):
    """准确提取页面可见字符。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.all_chars = set()
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in VOID_TAGS:
            return
        if t in SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in VOID_TAGS:
            return
        if t in SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        for ch in data:
            if not ch.isspace():
                self.all_chars.add(ch)


def load_src_bytes():
    global _SRC_TTF_BYTES
    if _SRC_TTF_BYTES is None:
        if not os.path.exists(SRC_FONT):
            return None
        with lzma.open(SRC_FONT, "rb") as fh:
            _SRC_TTF_BYTES = fh.read()
    return _SRC_TTF_BYTES


def load_src_cmap():
    data = load_src_bytes()
    if data is None:
        return None
    return {chr(o) for o in TTFont(io.BytesIO(data)).getBestCmap()}


def collect_chars(src_cmap=None):
    if not os.path.isdir(PUBLIC):
        sys.exit(f"找不到 {PUBLIC}，请先执行 hugo")

    reg_chars = set(ALWAYS) | ASCII
    home_core = set(ALWAYS) | ASCII
    doc_freq = Counter()
    pages = 0

    home_path = os.path.normpath(os.path.join(PUBLIC, "index.html"))
    for root, _, files in os.walk(PUBLIC):
        for name in files:
            if not name.endswith(".html"):
                continue
            path = os.path.normpath(os.path.join(root, name))
            with open(path, encoding="utf-8", errors="ignore") as fh:
                raw = fh.read()
            parser = PageCharCollector()
            parser.feed(raw)
            parser.close()

            pages += 1
            reg_chars |= parser.all_chars
            if path == home_path:
                home_core |= parser.all_chars
            for ch in parser.all_chars:
                doc_freq[ch] += 1

    if src_cmap is not None:
        reg_chars &= src_cmap
        home_core &= src_cmap

    return reg_chars, home_core, doc_freq, pages


def partition_regular(reg_chars, home_core, doc_freq):
    """按频次切为 6 片：s0=首页+导航+符号，s1=最高频 500 字，s2..s5 均分余量。"""
    s0 = set(reg_chars) & set(home_core)
    rest = sorted(reg_chars - s0, key=lambda ch: (-doc_freq[ch], ord(ch)))
    s1 = set(rest[:S1_SIZE])
    tail = rest[S1_SIZE:]

    rem_count = REG_SLICE_COUNT - 2
    buckets = [set() for _ in range(rem_count)]
    if tail:
        chunk = (len(tail) + rem_count - 1) // rem_count
        for i in range(rem_count):
            buckets[i] = set(tail[i * chunk : (i + 1) * chunk])

    return [s0, s1, *buckets]


def unicode_range(chars):
    """把字符集编码为紧凑的 CSS unicode-range 字符串（合并连续码位）。"""
    cps = sorted(ord(c) for c in chars)
    if not cps:
        return ""
    ranges = []
    start = prev = cps[0]
    for cp in cps[1:]:
        if cp == prev + 1:
            prev = cp
        else:
            ranges.append(f"U+{start:X}" if start == prev else f"U+{start:X}-{prev:X}")
            start = prev = cp
    ranges.append(f"U+{start:X}" if start == prev else f"U+{start:X}-{prev:X}")
    return ",".join(ranges)


def render_faces_block(reg_slices, url_prefix, compressed):
    """生成 I.MingCP 的 @font-face 规则块（SCSS 模板版或压缩 CSS 版）。"""
    blocks = []
    for name, chars in reg_slices:
        ur = unicode_range(chars)
        if not ur:
            continue
        if compressed:
            blocks.append(
                f"@font-face{{font-family:'I.MingCP';font-display:swap;"
                f"src:url(\"{url_prefix}/{name}\") format(\"woff2\");"
                f"font-weight:400;font-style:normal;unicode-range:{ur}}}"
            )
        else:
            blocks.append(
                "@font-face {\n"
                "    font-family: 'I.MingCP';\n"
                "    font-display: swap;\n"
                f"    src: url('{url_prefix}/{name}') format('woff2');\n"
                "    font-weight: 400;\n"
                "    font-style: normal;\n"
                f"    unicode-range: {ur};\n"
                "}"
            )

    if compressed:
        return "/*! iming-faces:start */" + "".join(blocks) + "/*! iming-faces:end */"
    return (
        "// 由 `npm run fonts:sync`（scripts/subset-iming.py --write-static）自动生成，请勿手动编辑。\n"
        "/*! iming-faces:start */\n"
        + "\n".join(blocks)
        + "\n/*! iming-faces:end */\n"
    )


def build_options():
    opts = Options()
    opts.flavor = "woff2"
    opts.layout_features = ["*"]
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    opts.drop_tables += ["BASE", "VORG", "meta"]
    return opts


def subset(ttf_bytes, dst, chars):
    font = TTFont(io.BytesIO(ttf_bytes))
    sub = Subsetter(build_options())
    sub.populate(unicodes=[ord(c) for c in chars])
    sub.subset(font)
    font.flavor = "woff2"
    font.save(dst)
    return os.path.getsize(dst)


def file_digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:8]


def glyph_digest(chars, src_font):
    """基于字形集合与源字体指纹的确定性 8 位哈希，避免 woff2 重压时间戳差异。"""
    h = hashlib.sha256()
    h.update(os.path.basename(src_font).encode("utf-8"))
    h.update(str(os.path.getsize(src_font)).encode("utf-8"))
    h.update("".join(sorted(chars)).encode("utf-8"))
    return h.hexdigest()[:8]


def inspect_static(reg_chars, home_core):
    """检查 static/fonts 下已有 6 个分片及 _iming-faces.scss 是否完整覆盖本次用字。"""
    reasons = []
    reg_cmaps = []
    for name in REG_NAMES:
        path = os.path.join(STATIC_FONTS, name)
        if not os.path.exists(path):
            return False, None, f"缺少 {name}"
        reg_cmaps.append((name, {chr(o) for o in TTFont(path).getBestCmap()}))

    static_reg_union = set().union(*(c for _, c in reg_cmaps))
    s0_chars = reg_cmaps[0][1]

    miss_reg = sorted(reg_chars - static_reg_union)
    miss_s0 = sorted((reg_chars & home_core) - s0_chars)

    if miss_reg:
        sample = "".join(miss_reg[:8])
        reasons.append(f"缺 {len(miss_reg)} 字({sample})")
    if miss_s0:
        sample = "".join(miss_s0[:8])
        reasons.append(f"首页 s0 缺 {len(miss_s0)} 字({sample})")

    if reasons:
        return False, reg_cmaps, "；".join(reasons)

    if not os.path.exists(SCSS_FACES):
        return False, reg_cmaps, "缺少 _iming-faces.scss"
    with open(SCSS_FACES, encoding="utf-8") as fh:
        scss_text = fh.read()
    if not all(name in scss_text for name in REG_NAMES):
        return False, reg_cmaps, "_iming-faces.scss 分片声明不完整"

    return True, reg_cmaps, ""


def fingerprint_and_patch(iming_digests, faces_override=None):
    """给 public/fonts 下所有 woff2 加上内容哈希，并回写 CSS / HTML；主 CSS 重算指纹。"""
    font_mapping = {}
    hashed_stems = {}

    for old_name, digest in iming_digests.items():
        path = os.path.join(OUT_DIR, old_name)
        stem = old_name[: -len(".woff2")]
        new_name = f"{stem}.{digest}.woff2"
        shutil.copyfile(path, os.path.join(OUT_DIR, new_name))
        font_mapping[old_name] = new_name
        hashed_stems[stem] = new_name

    # 为其余静态 woff2（如 Amstelvar-Italic、Lato、Source Code Pro、Cinzel、glyph-correction）加内容哈希
    for path in sorted(glob.glob(os.path.join(OUT_DIR, "*.woff2"))):
        old_name = os.path.basename(path)
        if old_name in font_mapping or HASHED_WOFF2_RE.search(old_name):
            continue
        stem = old_name[: -len(".woff2")]
        d = file_digest(path)
        new_name = f"{stem}.{d}.woff2"
        shutil.copyfile(path, os.path.join(OUT_DIR, new_name))
        font_mapping[old_name] = new_name
        hashed_stems[stem] = new_name

    def patch_text(text):
        for old_name, new_name in font_mapping.items():
            text = re.sub(
                rf"(?<![0-9A-Za-z._-]){re.escape(old_name)}",
                new_name,
                text,
            )
        return text

    css_mapping = {}
    for css_path in sorted(glob.glob(os.path.join(PUBLIC, "css", "*.css"))):
        css_dir = os.path.dirname(css_path)
        old_css = os.path.basename(css_path)
        with open(css_path, encoding="utf-8") as fh:
            orig_css = fh.read()

        patched_css = orig_css
        if faces_override is not None and FACES_BLOCK_RE.search(patched_css):
            patched_css = FACES_BLOCK_RE.sub(lambda _: faces_override, patched_css, count=1)

        patched_css = patch_text(patched_css)
        if patched_css == orig_css:
            continue

        m = HASHED_CSS_RE.match(old_css)
        if m:
            new_digest = hashlib.sha256(patched_css.encode("utf-8")).hexdigest()
            new_css = f"{m.group('prefix')}.{new_digest}.css"
        else:
            new_css = old_css

        new_path = os.path.join(css_dir, new_css)
        with open(new_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(patched_css)
        if new_css != old_css and os.path.exists(css_path):
            os.remove(css_path)
            css_mapping[old_css] = new_css

    for old_css, new_css in css_mapping.items():
        print(f"{old_css} -> {new_css}")

    html_mapping = dict(font_mapping)
    html_mapping.update(css_mapping)
    for root, _, files in os.walk(PUBLIC):
        for name in files:
            if not name.endswith(".html"):
                continue
            p = os.path.join(root, name)
            with open(p, encoding="utf-8") as fh:
                orig = fh.read()
            patched = orig
            for old_name, new_name in html_mapping.items():
                patched = re.sub(
                    rf"(?<![0-9A-Za-z._-]){re.escape(old_name)}",
                    new_name,
                    patched,
                )
            if patched != orig:
                with open(p, "w", encoding="utf-8", newline="") as fh:
                    fh.write(patched)

    for stem, keep_name in hashed_stems.items():
        for stray in glob.glob(os.path.join(OUT_DIR, f"{stem}.*.woff2")):
            if os.path.basename(stray) != keep_name:
                os.remove(stray)

    for old_name, new_name in sorted(font_mapping.items()):
        print(f"{old_name} -> {new_name}")


def main():
    args = sys.argv[1:]
    check_only = "--check" in args
    write_static = "--write-static" in args
    force = "--force" in args

    src_cmap = load_src_cmap()
    reg_chars, home_core, doc_freq, pages = collect_chars(src_cmap=src_cmap)
    covered, static_reg, reason = inspect_static(reg_chars, home_core)

    if check_only:
        print(f"扫描 {pages} 个页面，I.MingCP 用字 {len(reg_chars)} 个（首页核心 {len(home_core)} 个）")
        if covered:
            print("static/fonts 分片覆盖完整")
            sys.exit(0)
        print(f"覆盖不完整：{reason}")
        sys.exit(1)

    if not os.path.exists(SRC_FONT):
        if covered:
            print(f"找不到源字体 {SRC_FONT}，沿用 static/fonts 已有分片")
            return
        sys.exit(f"找不到源字体 {SRC_FONT}，且 static/fonts 未覆盖全部用字：{reason}")

    os.makedirs(OUT_DIR, exist_ok=True)
    reuse = covered and not force and not write_static

    faces_override = None
    if reuse:
        total = 0
        for name, _ in static_reg:
            src = os.path.join(STATIC_FONTS, name)
            dst = os.path.join(OUT_DIR, name)
            shutil.copyfile(src, dst)
            total += os.path.getsize(dst)
        print(
            f"复用 static/fonts 已有分片（I.MingCP {len(reg_chars)} 字，共 {total / 1024:.1f} KB），跳过子集化"
        )
        active_reg = static_reg
    else:
        ttf_bytes = load_src_bytes()
        slices = partition_regular(reg_chars, home_core, doc_freq)
        active_reg = []
        reg_total = 0
        for name, chars in zip(REG_NAMES, slices):
            dst = os.path.join(OUT_DIR, name)
            size = subset(ttf_bytes, dst, chars)
            reg_total += size
            active_reg.append((name, chars))
            print(f"{name}: {size / 1024:7.1f} KB（{len(chars)} 字）")

        total_before = os.path.getsize(SRC_FONT)
        print(
            f"页面 {pages} 个；{total_before / 1024 / 1024:.1f} MB -> "
            f"{reg_total / 1024:.1f} KB（I.MingCP 6 片）"
        )

        # 慢路径（未固化进 _iming-faces.scss）时，直接用最新 unicode-range 覆写 public CSS 中的 @font-face 区块
        faces_override = render_faces_block(active_reg, url_prefix="/fonts", compressed=True)

        if not covered and not write_static:
            print(
                f"提示：{reason}，本次已重新切分。"
                "本地跑一次 `npm run fonts:sync` 可将分片与 _iming-faces.scss 固化，之后回到快路径。"
            )

    if write_static:
        os.makedirs(STATIC_FONTS, exist_ok=True)
        for name, _ in active_reg:
            shutil.copyfile(os.path.join(OUT_DIR, name), os.path.join(STATIC_FONTS, name))
            print(f"static/fonts/{name} 已更新")

        scss_content = render_faces_block(active_reg, url_prefix="#{$baseRelURL}/fonts", compressed=False)
        with open(SCSS_FACES, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(scss_content)
        print("assets/scss/custom/_iming-faces.scss 已更新")

    iming_digests = {name: glyph_digest(chars, SRC_FONT) for name, chars in active_reg}

    try:
        fingerprint_and_patch(iming_digests, faces_override=faces_override)
    except Exception as exc:
        print(f"警告：加内容哈希失败（{exc}），继续使用无哈希文件名")


if __name__ == "__main__":
    main()
