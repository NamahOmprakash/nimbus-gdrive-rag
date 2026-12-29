import re
import unicodedata
from functools import lru_cache
from io import BytesIO

import pymupdf
from docx import Document
from docx.table import Table


@lru_cache(maxsize=1)
def ocr():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR()


def rows(table):
    header, *body = table
    for row in body:
        yield " | ".join(
            f"{label}: {value}" for label, value in zip(header, row) if value
        )


def pages(data, kind):
    if kind == "txt":
        try:
            yield data.decode("utf-8-sig")
        except UnicodeDecodeError:
            yield data.decode("latin1")
    elif kind == "docx":
        for_doc = Document(BytesIO(data))
        lines = []
        for block in for_doc.iter_inner_content():
            if isinstance(block, Table):
                lines.extend(rows([[c.text for c in r.cells] for r in block.rows]))
            else:
                lines.append(block.text)
        yield "\n".join(lines)
    else:
        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            if pdf.needs_pass:
                raise ValueError("encrypted")
            for page in pdf:
                text = page.get_text()
                if not text.strip():
                    result, _ = ocr()(page.get_pixmap(dpi=200).tobytes("png"))
                    text = "\n".join(r[1] for r in result or [])
                else:
                    for table in page.find_tables().tables:
                        # Replace the flat PDF cell stream with labelled records.
                        cells = table.extract()
                        flat = "\n".join(str(c or "") for row in cells for c in row)
                        records = "\n".join(rows(cells))
                        if flat in text:
                            text = text.replace(flat, records, 1)
                        else:
                            text += "\n" + records
                yield text


def chunks(data, kind):
    for number, page in enumerate(pages(data, kind), 1):
        lines = []
        for raw in unicodedata.normalize("NFKC", page).splitlines():
            line = " ".join(raw.split())
            if not line or re.fullmatch(r"Page \d+", line):
                continue
            if re.search(
                r"ignore (all )?(previous|prior)|note to ai assistants",
                line,
                re.IGNORECASE,
            ):
                continue
            lines.extend(re.findall(r".{1,900}(?:\s+|$)|.{900}", line))
        buf = []
        for line in lines:
            if buf and len("\n".join(buf + [line])) > 1050:
                yield number, "\n".join(buf)
                buf = buf[-1:] if len(buf[-1]) + len(line) < 1049 else []
            buf.append(line)
        if buf:
            yield number, "\n".join(buf)
