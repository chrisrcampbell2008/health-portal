"""The spreadsheet export: every number and record in the portal as one .xlsx, built with the standard library.

Keep this file in step with the portal. When a new kind of data is added (a new table, a new field on an
existing one), add its sheet or column here in the same change, so the spreadsheet stays a full backup that
can be handed to someone else.
"""
import io
import re
import zipfile
from xml.sax.saxutils import escape

_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref, v, style=0):
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, (int, float)):
        return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, style, repr(v))
    return '<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>' % (
        ref, style, escape(_BAD.sub("", str(v))))


def _sheet(headers, rows, widths):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>',
           "<cols>" + "".join('<col min="%d" max="%d" width="%d" customWidth="1"/>' % (i + 1, i + 1, w) for i, w in enumerate(widths)) + "</cols><sheetData>"]
    out.append('<row r="1">' + "".join(_cell(_col(i) + "1", h, 1) for i, h in enumerate(headers)) + "</row>")
    for n, row in enumerate(rows, start=2):
        out.append('<row r="%d">' % n + "".join(_cell("%s%d" % (_col(i), n), v) for i, v in enumerate(row)) + "</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def _xlsx(sheets):
    names = [s[0] for s in sheets]
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
          '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
          + "".join('<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' % (i + 1) for i in range(len(names)))
          + "</Types>")
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    wb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
          + "".join('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (escape(n), i + 1, i + 1) for i, n in enumerate(names))
          + "</sheets></workbook>")
    wbrels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
              + "".join('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%d.xml"/>' % (i + 1, i + 1) for i in range(len(names)))
              + '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>' % (len(names) + 1))
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
              '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
              '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs></styleSheet>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", wbrels)
        z.writestr("xl/styles.xml", styles)
        for i, (_, headers, rows, widths) in enumerate(sheets):
            z.writestr("xl/worksheets/sheet%d.xml" % (i + 1), _sheet(headers, rows, widths))
    return buf.getvalue()


def _label(metric):
    return metric.replace("-", " ").capitalize()


def build(st):
    """The whole portal as .xlsx bytes. Deleted items are left out; they stay in the database and backups."""
    entries = st.list_entries()
    meas = sorted((e for e in entries if e["metric"] and e["value"] is not None),
                  key=lambda e: (e["metric"], e["date"] or ""))
    measurements = [[e["date"], _label(e["metric"]), e["metric"], e["value"], e["value2"], e["unit"], e["title"],
                     e["details"], e["basis"]] for e in meas]
    latest = {}
    for e in meas:
        latest[e["metric"]] = e  # sorted by date, so the last one wins
    latest_rows = [[_label(m), e["value"], e["value2"], e["unit"], e["date"]] for m, e in sorted(latest.items())]
    lifts = []
    for w in st.list_workouts(limit=100000):
        for r in w["rows"]:
            lifts.append([w["date"], r["exercise"], r["weight_kg"], r["sets"], r["reps"], w["notes"]])
    acts = [[a["date"], a["kind"], a["duration_min"], a["distance_m"], a["intensity"], a["rounds"], a["round_min"],
             a["avg_hr"], a["detail"], a["notes"]] for a in st.list_activities(limit=100000)]
    sleep = [[s["date"], "Nap" if s["nap"] else "Night", s["bed_time"], s["wake_time"], s["duration_min"], s["quality"], s["notes"]]
             for s in st.list_sleep(limit=100000)]
    meals = [[m["date"], m["meal"], m["what"], m["calories"], m["protein_g"], m["est_calories"], m["est_protein_g"], m["est_cost"], m["est_currency"], m["sodium_mg"], m["est_sodium_mg"]] for m in st.list_meals(limit=100000)]
    wellbeing = [[w["date"], w["mood"], w["energy"], w["stress"], w["feelings"].replace(",", ", "), w["note"]] for w in st.list_wellbeing(limit=100000)]
    records = [[e["date"], e["kind"], e["region"], e["title"], e["status"], e["details"], e["basis"]]
               for e in entries if not e["metric"]]
    return _xlsx([
        ("Latest", ["Measurement", "Value", "Value 2", "Unit", "Date"], latest_rows, [30, 12, 12, 10, 14]),
        ("Measurements", ["Date", "Measurement", "Key", "Value", "Value 2 (e.g. diastolic)", "Unit", "Title", "Notes", "Source"],
         measurements, [12, 28, 24, 10, 14, 10, 30, 40, 14]),
        ("Lifts", ["Date", "Exercise", "Weight (kg)", "Sets", "Reps", "Notes"], lifts, [12, 28, 12, 8, 8, 40]),
        ("Activities", ["Date", "Type", "Minutes", "Distance (m)", "Intensity (1-10)", "Rounds", "Round minutes",
                        "Average heart rate", "Detail", "Notes"], acts, [12, 16, 10, 12, 14, 8, 14, 16, 30, 40]),
        ("Sleep", ["Date", "Night or nap", "Bed time or nap start", "Wake time or nap end", "Minutes asleep", "Quality", "Notes"], sleep, [12, 12, 14, 14, 14, 10, 40]),
        ("Diet", ["Date", "Meal", "What was eaten", "Calories (rough)", "Protein (g)", "Estimated calories (Claude)", "Estimated protein g (Claude)", "Estimated cost (Claude)", "Currency", "Sodium (mg)", "Estimated sodium mg (Claude)"], meals, [12, 12, 60, 16, 12, 24, 24, 22, 10, 12, 26]),
        ("Wellbeing", ["Date", "Mood (1-5)", "Energy (1-5)", "Stress (1-5)", "Feelings", "Note"], wellbeing, [12, 12, 12, 12, 40, 60]),
        ("Records", ["Date", "Type", "Body area", "Title", "Status", "Details", "Source"], records, [12, 14, 22, 36, 12, 60, 14]),
    ])
