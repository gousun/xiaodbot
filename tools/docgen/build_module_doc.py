# -*- coding: utf-8 -*-
"""Draw per-module wiring schematics (PNG) and build a Word document."""
import os
import sys

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "kicad"))
sys.path.insert(0, os.path.join(ROOT, "tools", "eda"))

from symbols import SYMBOLS  # noqa: E402
from gen_pinlist import MAIN_MODULES, DRIVER_MODULES  # noqa: E402

OUT_IMG = os.path.join(ROOT, "plan", "module_diagrams")
os.makedirs(OUT_IMG, exist_ok=True)

FONT_PATH = "C:/Windows/Fonts/msyh.ttc"
if not os.path.exists(FONT_PATH):
    FONT_PATH = "C:/Windows/Fonts/simhei.ttf"


def font(sz):
    return ImageFont.truetype(FONT_PATH, sz)


def net_color(net):
    if net is None:
        return "#888888"
    if net == "GND":
        return "#222222"
    if net in ("3V3", "SYS", "VSYS", "VBUS", "BAT", "5V"):
        return "#C0392B"
    if net.startswith(("I2S", "I2C", "SPI", "LCD", "CAM", "USB", "MOD", "DPLUS", "USBDM")):
        return "#1565C0"
    if net.startswith(("CHG", "PGOOD", "TILT", "AMP", "LED", "EN", "BOOT", "MOTOR", "nFAULT")):
        return "#2E7D32"
    return "#555555"


def pin_rows(mod, ref):
    sym, val, fpo = mod.PARTS[ref]
    nc = set(map(tuple, mod.NC))
    rows = []
    for num, nm, side, et in SYMBOLS[sym]["pins"]:
        key = (ref, str(num))
        if key in nc:
            net = "NC"
        else:
            net = mod.NETMAP.get(key) or "?"
        rows.append((str(num), nm, net, side))
    return SYMBOLS[sym]["name"], val, rows


def comp_size(rows, title):
    f_pin = font(14)
    w_title = f_pin.getbbox(title)[2]
    w_body = 0
    for num, nm, net, side in rows:
        t = f"{num} {nm}".strip()
        w_body = max(w_body, f_pin.getbbox(t)[2])
    box_w = max(w_title + 24, w_body + 20, 96)
    line_h = 20
    box_h = 30 + len(rows) * line_h + 10
    return box_w, box_h, line_h


def draw_comp(d, xy, title, rows, f_title, f_pin):
    x, y = xy
    w, h, lh = comp_size(rows, title)
    d.rounded_rectangle([x, y, x + w, y + h], radius=6, outline="#1F3A5F", width=2, fill="#FFFFFF")
    d.text((x + w // 2, y + 14), title, font=f_title, fill="#1F3A5F", anchor="mm")
    d.line([x + 6, y + 26, x + w - 6, y + 26], fill="#1F3A5F", width=1)
    ty = y + 36
    for num, nm, net, side in rows:
        label = f"{num} {nm}".strip()
        if side == "L":
            d.text((x + 8, ty), label, font=f_pin, fill="#333333")
            stub_x0, stub_x1 = x, x - 14
        else:
            d.text((x + 8, ty), label, font=f_pin, fill="#333333")
            stub_x0, stub_x1 = x + w, x + w + 14
        d.line([stub_x0, ty + 7, stub_x1, ty + 7], fill=net_color(net), width=2)
        anchor_x = stub_x1 - 4 if side == "L" else stub_x1 + 4
        anc = "rm" if side == "L" else "lm"
        d.text((anchor_x, ty + 7), net if net != "NC" else "NC", font=f_pin, fill=net_color(net), anchor=anc + "")
        # PIL anchors: use explicit
        ty += 20
    return w, h


def text_w(f, s):
    return f.getbbox(s)[2]


def draw_module(mod, refs, title, out_png):
    f_title = font(15)
    f_pin = font(14)
    f_h = font(26)
    # gather comps
    comps = []
    for ref in refs:
        name, val, rows = pin_rows(mod, ref)
        t = f"{ref}  {val}"
        w, h, lh = comp_size(rows, t)
        stub = 150  # room for net text each side
        comps.append({"ref": ref, "title": t, "rows": rows, "w": w, "h": h, "outer": w + stub * 2})
    # pack into rows: target width 2300
    TARGET = 2300
    rows_of, cur, cur_w = [], [], 0
    for c in comps:
        add = c["outer"] + 30
        if cur and cur_w + add > TARGET:
            rows_of.append(cur)
            cur, cur_w = [], 0
        cur.append(c)
        cur_w += add
    if cur:
        rows_of.append(cur)

    pad_top = 60
    row_gap = 50
    widths, heights = [], []
    for rw in rows_of:
        widths.append(sum(c["outer"] for c in rw) + 30 * (len(rw) - 1))
        heights.append(max(c["h"] for c in rw))
    W = max(widths) + 80 if widths else 800
    H = pad_top + sum(heights) + row_gap * (len(rows_of) - 1) + 40
    img = Image.new("RGB", (W, H), "#FAFBFC")
    d = ImageDraw.Draw(img)
    d.text((W // 2, 28), title, font=f_h, fill="#1F3A5F", anchor="mm")
    y = pad_top
    for rw, rh in zip(rows_of, heights):
        # compute total outer to center
        total = sum(c["outer"] for c in rw) + 30 * (len(rw) - 1)
        x = (W - total) // 2
        for c in rw:
            stub = 150
            cx = x + stub  # box left edge... box occupies [x+stub, x+stub+w], nets left into [x, x+stub]
            # draw box+rows manually to control stub origin
            bx, by = cx, y
            w, h = c["w"], c["h"]
            d.rounded_rectangle([bx, by, bx + w, by + h], radius=6, outline="#1F3A5F", width=2, fill="#FFFFFF")
            d.text((bx + w // 2, by + 14), c["title"], font=f_title, fill="#1F3A5F", anchor="mm")
            d.line([bx + 6, by + 26, bx + w - 6, by + 26], fill="#1F3A5F", width=1)
            ty = by + 36
            for num, nm, net, side in c["rows"]:
                label = f"{num} {nm}".strip()
                d.text((bx + 8, ty), label, font=f_pin, fill="#333333")
                if side == "L":
                    x0, x1 = bx, bx - 14
                    d.line([x0, ty + 7, x1, ty + 7], fill=net_color(net), width=2)
                    d.text((x1 - 4, ty + 7), net if net != "NC" else "NC", font=f_pin, fill=net_color(net), anchor="rm")
                else:
                    x0, x1 = bx + w, bx + w + 14
                    d.line([x0, ty + 7, x1, ty + 7], fill=net_color(net), width=2)
                    d.text((x1 + 4, ty + 7), net if net != "NC" else "NC", font=f_pin, fill=net_color(net), anchor="lm")
                ty += 20
            x += c["outer"] + 30
        y += rh + row_gap
    # legend
    ly = H - 24
    lx = 40
    for label, col in (("电源", "#C0392B"), ("地", "#222222"), ("数字总线", "#1565C0"), ("控制/状态", "#2E7D32"), ("其他", "#555555")):
        d.line([lx, ly, lx + 26, ly], fill=col, width=3)
        d.text((lx + 32, ly), label, font=f_pin, fill=col, anchor="lm")
        lx += 40 + text_w(f_pin, label)
    img.save(out_png)
    return out_png


def module_data(mod, refs):
    """Return list of (ref, val, [(pin, name, net)]) for docx table."""
    nc = set(map(tuple, mod.NC))
    out = []
    for ref in refs:
        sym, val, fpo = mod.PARTS[ref]
        pins = []
        for num, nm, side, et in SYMBOLS[sym]["pins"]:
            key = (ref, str(num))
            if key in nc:
                net = "（NC 不接）"
            else:
                net = mod.NETMAP.get(key) or "??"
            pins.append((str(num), nm, net))
        out.append((ref, val, pins))
    return out


def set_cjk_style(doc):
    from docx.oxml.ns import qn
    for sname in ("Normal", "Heading 1", "Heading 2", "Heading 3", "Title", "Caption"):
        try:
            st = doc.styles[sname]
        except KeyError:
            continue
        st.font.name = "微软雅黑"
        rpr = st.element.get_or_add_rPr()
        rfonts = rpr.get_or_add_rFonts()
        rfonts.set(qn("w:eastAsia"), "微软雅黑")


def build_docx(png_paths_and_meta):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt, RGBColor

    doc = Document()
    set_cjk_style(doc)
    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.left_margin = Cm(2.0)
        sec.right_margin = Cm(2.0)
        sec.top_margin = Cm(2.2)
        sec.bottom_margin = Cm(2.2)

    t = doc.add_heading("Spheribot 模块接线原理图", level=0)
    t.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p = doc.add_paragraph("按功能模块分组的接线图 + 引脚网络表。数据源：plan/hardware-schematic.md 网表（与 pin-connections.md 一致）。")
    p.runs[0].font.size = Pt(10.5)
    p.runs[0].font.color.rgb = RGBColor(0x59, 0x59, 0x59)
    doc.add_paragraph("图例：红色=电源轨（3V3/SYS/VBUS/BAT/5V），黑色=地，蓝色=数字总线（I2S/I2C/SPI/摄像头/USB），绿色=控制状态，灰色=其他。同名网络标签即电气相连。")

    for board_title, sections in png_paths_and_meta:
        doc.add_heading(board_title, level=1)
        for sec in sections:
            doc.add_heading(sec["title"], level=2)
            cap = doc.add_paragraph(sec["caption"], style="Caption")
            # image
            doc.add_picture(sec["png"], width=Cm(17.0))
            doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
            # alt text
            try:
                inline = doc.inline_shapes[-1]._inline
                inline.docPr.set("descr", sec["title"] + " 接线原理图")
                inline.docPr.set("title", sec["title"])
            except Exception:
                pass
            if sec.get("passives"):
                pp = doc.add_paragraph()
                run = pp.add_run("本模块阻容/小件：")
                run.bold = True
                pp.add_run(sec["passives"])
                pp.runs[-1].font.size = Pt(10)
            # pin table
            doc.add_heading("引脚网络表", level=3)
            table = doc.add_table(rows=1, cols=3)
            table.style = "Table Grid"
            hdr = table.rows[0].cells
            hdr[0].text = "器件"
            hdr[1].text = "引脚"
            hdr[2].text = "连接到（网络）"
            for ref, val, pins in sec["data"]:
                for i, (num, nm, net) in enumerate(pins):
                    row = table.add_row().cells
                    if i == 0:
                        row[0].text = f"{ref}（{val}）"
                    else:
                        row[0].text = ""
                    row[1].text = f"{num} {nm}".strip()
                    row[2].text = net
            # narrow fonts in table
            for row in table.rows:
                for cell in row.cells:
                    for par in cell.paragraphs:
                        for run in par.runs:
                            run.font.size = Pt(9)

    out = os.path.join(ROOT, "plan", "模块接线原理图.docx")
    doc.save(out)
    return out


def main():
    import design_main as M
    import design_driver as D

    def passives_line(mod, refs):
        items = []
        for r in refs:
            sym, val, fpo = mod.PARTS[r]
            if SYMBOLS[sym]["ref"] in ("R", "C", "L", "D", "LED"):
                items.append(f"{r}={val}")
        return "、".join(items)

    sections_main, sections_drv = [], []
    for idx, (title, refs) in enumerate(MAIN_MODULES, 1):
        png = os.path.join(OUT_IMG, f"main_{idx}.png")
        draw_module(M, refs, title, png)
        sections_main.append({
            "title": title,
            "png": png,
            "caption": f"图 主板-{idx} {title}",
            "passives": passives_line(M, refs),
            "data": module_data(M, refs),
        })
    for idx, (title, refs) in enumerate(DRIVER_MODULES, 1):
        png = os.path.join(OUT_IMG, f"driver_{idx}.png")
        draw_module(D, refs, title, png)
        sections_drv.append({
            "title": title,
            "png": png,
            "caption": f"图 子板-{idx} {title}",
            "passives": passives_line(D, refs),
            "data": module_data(D, refs),
        })
    out = build_docx([
        ("一、主板（spheribot-main）", sections_main),
        ("二、驱动子板（spheribot-driver）", sections_drv),
    ])
    print("docx:", out)
    print("images:", len(sections_main) + len(sections_drv))


if __name__ == "__main__":
    main()
