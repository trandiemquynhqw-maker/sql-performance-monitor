from datetime import datetime

from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

_PAGE_SIZE = landscape(A4)
_CHART_TOP_N = 10


def _top_n_chart(rows, metric_key, title):
    top = sorted(rows, key=lambda r: r[metric_key], reverse=True)[:_CHART_TOP_N]
    if not top:
        return None
    drawing = Drawing(_PAGE_SIZE[0] - 60 * mm, 90 * mm)
    drawing.add(String(0, 85 * mm, title, fontSize=11, fontName="Helvetica-Bold"))
    chart = VerticalBarChart()
    chart.x, chart.y = 20 * mm, 5 * mm
    chart.width = _PAGE_SIZE[0] - 100 * mm
    chart.height = 70 * mm
    chart.data = [[r[metric_key] for r in top]]
    chart.categoryAxis.categoryNames = [f"#{i + 1}" for i in range(len(top))]
    chart.categoryAxis.labels.fontSize = 7
    chart.valueAxis.valueMin = 0
    chart.bars[0].fillColor = colors.HexColor("#1769aa")
    drawing.add(chart)
    return drawing


def build_pdf_report(path, rows, *, server, database, period_label, threshold_ms, generated_at: datetime):
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=_PAGE_SIZE, title="Báo cáo mẫu SQL chậm")
    story = [
        Paragraph("Báo cáo mẫu SQL chạy chậm — SQL Slow Monitor", styles["Title"]),
        Paragraph(f"Server/Database: {server} / {database}", styles["Normal"]),
        Paragraph(f"Khoảng thời gian: {period_label}", styles["Normal"]),
        Paragraph(f"Ngưỡng lọc áp dụng: {threshold_ms} ms", styles["Normal"]),
        Paragraph(f"Xuất lúc: {generated_at.strftime('%Y-%m-%d %H:%M:%S %Z')}", styles["Normal"]),
        Paragraph(
            "Nguồn dữ liệu: sys.query_store_* trên SQL Server (Query Store), đã lọc theo "
            "Lâu nhất (ms) >= ngưỡng. Số liệu là tổng hợp của nguồn, không phải từng lượt riêng lẻ.",
            styles["Normal"],
        ),
        Spacer(1, 8 * mm),
    ]

    chart = _top_n_chart(rows, "max_duration_ms", f"Top {_CHART_TOP_N} mẫu chậm nhất (Lâu nhất, ms)")
    if chart:
        story.append(chart)
        story.append(Spacer(1, 6 * mm))

    header = ["Query ID", "Mẫu SQL / procedure", "Số lượt chạy", "TB (ms)", "Lâu nhất (ms)", "Lần chạy cuối"]
    data = [header]
    for r in rows:
        pattern = (r["pattern"] or "")[:120]
        last = r["last_execution_utc"].strftime("%Y-%m-%d %H:%M") if r["last_execution_utc"] else ""
        data.append([
            str(r["query_id"]), pattern, str(r["execution_count"]),
            f"{r['avg_duration_ms']:.1f}", f"{r['max_duration_ms']:.1f}", last,
        ])
    table = Table(data, repeatRows=1, colWidths=[20 * mm, 120 * mm, 22 * mm, 22 * mm, 26 * mm, 32 * mm])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1769aa")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f2f2")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story.append(table)
    doc.build(story)
    return len(rows)
