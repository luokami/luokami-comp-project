"""从本机旧核查导出补录历史，只读取有房源图片锚点的主表行。"""
from pathlib import Path
from posixpath import normpath
from zipfile import ZipFile
from xml.etree import ElementTree as ET


def exported_rows(path):
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
          "d": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"}
    with ZipFile(path) as archive:
        names = set(archive.namelist())
        if "xl/worksheets/sheet1.xml" not in names:
            return []
        def read(name):
            if archive.getinfo(name).file_size > 25_000_000:
                raise ValueError("worksheet metadata too large")
            return ET.fromstring(archive.read(name))
        strings = []
        if "xl/sharedStrings.xml" in names:
            strings = ["".join(e.itertext()) for e in read("xl/sharedStrings.xml")]
        sheet = read("xl/worksheets/sheet1.xml")
        data = []
        for row in sheet.findall("m:sheetData/m:row", ns):
            cells = {}
            for cell in row.findall("m:c", ns):
                coordinate = cell.get("r", "")
                col = "".join(c for c in coordinate if c.isalpha())
                value = cell.find("m:v", ns)
                text = value.text if value is not None else ""
                if cell.get("t") == "s":
                    text = strings[int(text)]
                elif cell.get("t") == "inlineStr":
                    text = "".join(e.text or "" for e in cell.findall("m:is//m:t", ns))
                cells[col] = text
            data.append((int(row.get("r")), cells))
        if not data:
            return []
        header = data[0][1]
        address = next((k for k,v in header.items() if v == "地址"), None)
        url = next((k for k,v in header.items() if v == "网址"), None)
        def number(col):
            value = 0
            for char in col:
                value = value*26 + ord(char)-64
            return value-1
        photo_columns = {number(k) for k,v in header.items() if v and v.startswith("房源照片")}
        drawing = sheet.find("m:drawing", ns)
        relpath = "xl/worksheets/_rels/sheet1.xml.rels"
        if not address or not photo_columns or drawing is None or relpath not in names:
            return []
        relid = drawing.get("{"+ns["r"]+"}id")
        target = next((e.get("Target") for e in read(relpath) if e.get("Id") == relid), None)
        if not target:
            return []
        drawing_path = target.lstrip("/") if target.startswith("/") else normpath("xl/worksheets/"+target)
        visible = set()
        for anchor in read(drawing_path):
            origin = anchor.find("d:from", ns)
            if origin is not None and anchor.find("d:pic", ns) is not None:
                if int(origin.find("d:col", ns).text) in photo_columns:
                    visible.add(int(origin.find("d:row", ns).text)+1)
        return [dict(address=cells[address], listing_url=cells.get(url, ""))
                for row,cells in data[1:] if row in visible and cells.get(address)]
