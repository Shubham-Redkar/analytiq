"""AnalytIQ Reports - Server-side PDF export renderer using ReportLab."""

import io
import logging
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.models.report import Report
from app.reports.contracts import (
    ChartBlock,
    ChartType,
    HeadingBlock,
    LimitationNoticeBlock,
    ParagraphBlock,
    ReportDocument,
    ResultTableBlock,
    ScalarMetricBlock,
    VerifiedFindingBlock,
)
from app.reports.formatter import MetricSemanticKind, format_semantic_value, infer_metric_kind
from reportlab.graphics.charts.barcharts import HorizontalBarChart, VerticalBarChart
from reportlab.graphics.charts.linecharts import HorizontalLineChart
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


class NumberedCanvas:
    """Custom canvas wrapper to render page numbers and AnalytIQ branding."""

    pass


def draw_page_decorations(canvas: Any, doc: Any) -> None:
    """Render persistent page header/footer with AnalytIQ branding and page numbering."""
    canvas.saveState()
    page_num = canvas.getPageNumber()
    width, height = A4

    # Header Line
    canvas.setStrokeColor(colors.HexColor("#E4E4E7"))
    canvas.setLineWidth(0.5)
    canvas.line(54, height - 42, width - 54, height - 42)

    canvas.setFont("Helvetica-Bold", 8)
    canvas.setFillColor(colors.HexColor("#18181B"))
    canvas.drawString(54, height - 35, "AnalytIQ")
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#71717A"))
    canvas.drawString(96, height - 35, "— Intelligent Analysis. Verified Insights.")

    # Footer
    canvas.line(54, 42, width - 54, 42)
    canvas.drawString(54, 28, "Evidence-Grounded Analytical Report")
    canvas.drawRightString(width - 54, 28, f"Page {page_num}")
    canvas.restoreState()


def _truncate_axis_label(val: Any, max_len: int = 20) -> str:
    s = str(val if val is not None else "")
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _format_chart_category(x_axis_key: str, val: Any, max_len: int = 22) -> str:
    s = str(val if val is not None else "")
    if x_axis_key.lower() in ("pclass", "class", "passenger_class") and s in ("1", "2", "3"):
        s = f"Class {s}"
    return _truncate_axis_label(s, max_len=max_len)


def _render_reportlab_chart(blk: ChartBlock) -> Drawing | None:
    """Render a deterministic static bar, horizontal-bar, or line chart from ChartBlock data."""
    spec = blk.spec
    if not spec.data or not spec.x_axis_key or not spec.y_axis_key:
        return None
    if spec.chart_type not in (ChartType.BAR, ChartType.HORIZONTAL_BAR, ChartType.LINE):
        return None

    rows = spec.data[:12]  # Bound bars for readability
    labels = [_format_chart_category(spec.x_axis_key, r.get(spec.x_axis_key, ""), 22) for r in rows]
    raw_vals: list[float] = []
    for r in rows:
        v = r.get(spec.y_axis_key)
        try:
            raw_vals.append(float(v) if v is not None else 0.0)
        except (ValueError, TypeError):
            raw_vals.append(0.0)

    if not raw_vals:
        return None

    y_kind = infer_metric_kind(spec.y_axis_key, "", raw_vals)
    is_prop = y_kind == MetricSemanticKind.PROPORTION
    is_pct = y_kind == MetricSemanticKind.PERCENTAGE or spec.units == "%"

    # Convert 0..1 proportions to 0..100 for clean axis labels
    plot_vals = [v * 100.0 if is_prop else v for v in raw_vals]
    max_val = max(plot_vals) if plot_vals else 0.0
    min_val = min(0.0, min(plot_vals)) if plot_vals else 0.0

    drawing = Drawing(470, 175)

    if spec.chart_type == ChartType.HORIZONTAL_BAR:
        chart = HorizontalBarChart()
        chart.x = 125
        chart.y = 25
        chart.width = 320
        chart.height = 130
        # Reverse order so top-ranked bar appears at top of horizontal chart
        chart.data = [list(reversed(plot_vals))]
        chart.categoryAxis.categoryNames = list(reversed(labels))
        chart.categoryAxis.labels.fontSize = 7
        chart.categoryAxis.labels.fontName = "Helvetica"
        chart.valueAxis.valueMin = 0.0 if min_val >= 0 else min_val
        chart.valueAxis.valueMax = (
            100.0 if (is_prop or is_pct) and max_val <= 100.0 else max(max_val * 1.15, 1.0)
        )
        chart.valueAxis.labels.fontSize = 7
        if is_prop or is_pct:
            chart.valueAxis.labelTextFormat = "%.0f%%"
        chart.bars[0].fillColor = colors.HexColor("#3B82F6")
        chart.bars[0].strokeColor = colors.HexColor("#2563EB")
        drawing.add(chart)
        return drawing

    if spec.chart_type == ChartType.LINE:
        line_chart = HorizontalLineChart()
        line_chart.x = 45
        line_chart.y = 30
        line_chart.width = 400
        line_chart.height = 125
        line_chart.data = [plot_vals]
        line_chart.categoryAxis.categoryNames = labels
        line_chart.categoryAxis.labels.fontSize = 7
        line_chart.categoryAxis.labels.fontName = "Helvetica"
        line_chart.valueAxis.valueMin = 0.0 if min_val >= 0 else min_val
        line_chart.valueAxis.valueMax = (
            100.0 if (is_prop or is_pct) and max_val <= 100.0 else max(max_val * 1.15, 1.0)
        )
        line_chart.valueAxis.labels.fontSize = 7
        if is_prop or is_pct:
            line_chart.valueAxis.labelTextFormat = "%.0f%%"
        line_chart.lines[0].strokeColor = colors.HexColor("#2563EB")
        line_chart.lines[0].strokeWidth = 2
        drawing.add(line_chart)
        return drawing

    chart = VerticalBarChart()
    chart.x = 45
    chart.y = 30
    chart.width = 400
    chart.height = 125
    chart.data = [plot_vals]
    chart.categoryAxis.categoryNames = labels
    chart.categoryAxis.labels.fontSize = 7
    chart.categoryAxis.labels.fontName = "Helvetica"
    chart.valueAxis.valueMin = 0.0 if min_val >= 0 else min_val
    chart.valueAxis.valueMax = (
        100.0 if (is_prop or is_pct) and max_val <= 100.0 else max(max_val * 1.15, 1.0)
    )
    chart.valueAxis.labels.fontSize = 7
    if is_prop or is_pct:
        chart.valueAxis.labelTextFormat = "%.0f%%"
    chart.bars[0].fillColor = colors.HexColor("#3B82F6")
    chart.bars[0].strokeColor = colors.HexColor("#2563EB")
    drawing.add(chart)
    return drawing


class PDFExporter:
    """Renders structured ReportDocument into an accessible, publication-grade PDF."""

    @classmethod
    def export_report_to_pdf(cls, report: Report) -> bytes:
        """Render a Report entity into an A4 PDF byte array."""
        doc = ReportDocument.model_validate(report.document)
        buffer = io.BytesIO()

        pdf = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=54,
            rightMargin=54,
            topMargin=56,
            bottomMargin=54,
        )

        styles = getSampleStyleSheet()

        title_style = ParagraphStyle(
            "ReportTitle",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=20,
            leading=24,
            textColor=colors.HexColor("#09090B"),
            spaceAfter=6,
        )

        meta_style = ParagraphStyle(
            "ReportMeta",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#71717A"),
            spaceAfter=10,
        )

        h1_style = ParagraphStyle(
            "SectionH1",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=17,
            textColor=colors.HexColor("#18181B"),
            spaceBefore=12,
            spaceAfter=6,
            keepWithNext=True,
        )

        h2_style = ParagraphStyle(
            "SectionH2",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=15,
            textColor=colors.HexColor("#27272A"),
            spaceBefore=8,
            spaceAfter=4,
            keepWithNext=True,
        )

        body_style = ParagraphStyle(
            "ReportBody",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=13.5,
            textColor=colors.HexColor("#3F3F46"),
            spaceAfter=6,
        )

        finding_style = ParagraphStyle(
            "VerifiedFinding",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=13.5,
            textColor=colors.HexColor("#065F46"),
            backColor=colors.HexColor("#ECFDF5"),
            borderColor=colors.HexColor("#A7F3D0"),
            borderWidth=0.5,
            borderPadding=7,
            spaceAfter=6,
            borderRadius=4,
        )

        limitation_style = ParagraphStyle(
            "LimitationNotice",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=12.5,
            textColor=colors.HexColor("#9A3412"),
            backColor=colors.HexColor("#FFFBEB"),
            borderColor=colors.HexColor("#FDE68A"),
            borderWidth=0.5,
            borderPadding=6,
            spaceAfter=6,
            borderRadius=4,
        )

        note_style = ParagraphStyle(
            "AnalysisNote",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=12.5,
            textColor=colors.HexColor("#3F3F46"),
            backColor=colors.HexColor("#F4F4F5"),
            borderColor=colors.HexColor("#E4E4E7"),
            borderWidth=0.5,
            borderPadding=6,
            spaceAfter=6,
            borderRadius=4,
        )

        table_header_style = ParagraphStyle(
            "TableHeader",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#18181B"),
        )

        table_cell_style = ParagraphStyle(
            "TableCell",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#27272A"),
        )

        sql_style = ParagraphStyle(
            "EvidenceSQL",
            parent=styles["Normal"],
            fontName="Courier",
            fontSize=7.5,
            leading=10,
            textColor=colors.HexColor("#3F3F46"),
            leftIndent=8,
            spaceAfter=6,
            wordWrap="CJK",
        )

        ev_header_style = ParagraphStyle(
            "EvidenceHeader",
            parent=body_style,
            keepWithNext=True,
            spaceAfter=2,
        )

        chart_caption_style = ParagraphStyle(
            "ChartCaption",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#27272A"),
            spaceBefore=4,
            spaceAfter=2,
            keepWithNext=True,
        )

        bullet_style = ParagraphStyle(
            "SummaryBullet",
            parent=body_style,
            leftIndent=14,
            firstLineIndent=-8,
            spaceAfter=3,
        )

        story: list[Any] = []

        # A. Header Banner & Title
        status_str = (report.status or "ready").capitalize()
        story.append(Paragraph(xml_escape(doc.metadata.title), title_style))
        meta_line = (
            f"<b>Dataset:</b> {xml_escape(doc.metadata.dataset_name)} &nbsp;|&nbsp; "
            f"<b>Generated:</b> {doc.metadata.generated_at.strftime('%B %d, %Y')} &nbsp;|&nbsp; "
            f"<b>Status:</b> {xml_escape(status_str)}"
        )
        story.append(Paragraph(meta_line, meta_style))
        if doc.metadata.description:
            story.append(Paragraph(xml_escape(doc.metadata.description), body_style))
        story.append(
            HRFlowable(width="100%", thickness=1, color=colors.HexColor("#E4E4E7"), spaceAfter=10)
        )

        # B. Dataset Overview & Request Accounting
        ov = doc.dataset_overview
        story.append(Paragraph("Dataset Overview", h1_style))
        ov_parts = [
            f"<b>Records:</b> {ov.row_count:,}",
            f"<b>Columns:</b> {ov.column_count}",
        ]
        if ov.missing_cells is not None and ov.columns_with_missing is not None:
            ov_parts.append(
                f"<b>Missing Cells:</b> {ov.missing_cells:,} ({ov.columns_with_missing} columns)"
            )
        story.append(Paragraph(" &nbsp;|&nbsp; ".join(ov_parts), body_style))

        if ov.total_requests > 0:
            acct_parts = [
                f"<b>Total Requests:</b> {ov.total_requests}",
                f"<b>Completed Analytical:</b> {ov.completed_analytical_requests}",
                f"<b>Verified:</b> {ov.verified_requests}",
            ]
            if ov.clarification_requests > 0:
                acct_parts.append(f"<b>Clarifications:</b> {ov.clarification_requests}")
            if ov.unsupported_requests > 0:
                acct_parts.append(f"<b>Unsupported:</b> {ov.unsupported_requests}")
            if ov.failed_requests > 0:
                acct_parts.append(f"<b>Failed:</b> {ov.failed_requests}")
            story.append(Paragraph(" &nbsp;|&nbsp; ".join(acct_parts), meta_style))

        # C. Executive Summary
        story.append(Paragraph("Executive Summary", h1_style))
        for raw_line in doc.executive_summary.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("- "):
                story.append(Paragraph(f"• {xml_escape(line[2:])}", bullet_style))
            else:
                story.append(Paragraph(xml_escape(line), body_style))
        story.append(Spacer(1, 6))

        # Separate findings vs notes
        finding_sections = [
            s
            for s in doc.sections
            if s.visible and getattr(s, "section_kind", "finding") == "finding"
        ]
        note_sections = [
            s for s in doc.sections if s.visible and getattr(s, "section_kind", "finding") == "note"
        ]

        # D. Detailed Analytical Findings
        if finding_sections:
            story.append(Paragraph("Detailed Analytical Findings", h1_style))

        for sec in finding_sections:
            sec_header = Paragraph(xml_escape(sec.title), h2_style)
            lead_elements: list[Any] = [sec_header]
            trailing_elements: list[Any] = []
            has_scalar_card = any(isinstance(b, ScalarMetricBlock) for b in sec.blocks)
            compact_table_rows = 0
            has_chart = False

            for blk in sec.blocks:
                if isinstance(blk, HeadingBlock):
                    continue
                elif isinstance(blk, ParagraphBlock):
                    lead_elements.append(Paragraph(xml_escape(blk.text), body_style))
                elif isinstance(blk, VerifiedFindingBlock):
                    text = f"<b>[VERIFIED]</b> {xml_escape(blk.finding_text)}"
                    lead_elements.append(Paragraph(text, finding_style))
                elif isinstance(blk, ScalarMetricBlock):
                    unit_str = f" ({xml_escape(blk.unit)})" if blk.unit else ""
                    metric_html = (
                        f"<b>{xml_escape(blk.label)}:</b> <b>{xml_escape(str(blk.value))}</b>"
                        f"{unit_str}"
                    )
                    lead_elements.append(Paragraph(metric_html, body_style))
                elif isinstance(blk, LimitationNoticeBlock):
                    text = f"<b>Limitation:</b> {xml_escape(blk.notice_text)}"
                    trailing_elements.append(Paragraph(text, limitation_style))
                elif isinstance(blk, ChartBlock):
                    has_chart = True
                    chart_title = blk.spec.title or sec.title
                    caption = f"{chart_title} — Visualization"
                    try:
                        drawing = _render_reportlab_chart(blk)
                        if drawing is not None:
                            chart_group = KeepTogether(
                                [
                                    Paragraph(xml_escape(caption), chart_caption_style),
                                    drawing,
                                    Spacer(1, 6),
                                ]
                            )
                            trailing_elements.append(chart_group)
                        else:
                            trailing_elements.append(
                                Paragraph(
                                    "<i>Visualization could not be rendered for this result shape; "
                                    "see the tabular results above.</i>",
                                    meta_style,
                                )
                            )
                    except Exception as chart_err:
                        logging.getLogger(__name__).warning(
                            "Skipping PDF chart rendering fallback: %s", chart_err
                        )
                        trailing_elements.append(
                            Paragraph(
                                "<i>Visualization could not be rendered; "
                                "see tabular results above.</i>",
                                meta_style,
                            )
                        )
                elif isinstance(blk, ResultTableBlock):
                    # Avoid repeating a 1x1 table when a ScalarMetricBlock already presents it
                    if has_scalar_card and len(blk.rows) == 1 and len(blk.columns) == 1:
                        continue
                    compact_table_rows = len(blk.rows)
                    headers = [c.name.replace("_", " ").strip().capitalize() for c in blk.columns]
                    col_kinds = [
                        infer_metric_kind(
                            c.name,
                            c.type,
                            [r[i] for r in blk.rows[:25] if i < len(r)],
                        )
                        for i, c in enumerate(blk.columns)
                    ]

                    formatted_rows: list[list[str]] = []
                    for r in blk.rows[:25]:
                        f_row: list[str] = []
                        for i, cell in enumerate(r):
                            if cell is None:
                                f_row.append("")
                            elif (
                                i < len(col_kinds)
                                and isinstance(cell, (int, float))
                                and not isinstance(cell, bool)
                            ):
                                f_row.append(
                                    format_semantic_value(cell, col_kinds[i], max_decimals=2)
                                )
                            else:
                                f_row.append(str(cell))
                        formatted_rows.append(f_row)

                    col_max_lens = [max(len(h), 4) for h in headers]
                    for fr in formatted_rows:
                        for i, cell_str in enumerate(fr):
                            if i < len(col_max_lens) and len(cell_str) > col_max_lens[i]:
                                col_max_lens[i] = len(cell_str)

                    total_len = max(sum(col_max_lens), 1)
                    available_w = 480.0
                    col_widths = [
                        max(45.0, min(240.0, (cl / total_len) * available_w)) for cl in col_max_lens
                    ]
                    sum_w = sum(col_widths)
                    if sum_w > 0:
                        col_widths = [(w / sum_w) * available_w for w in col_widths]

                    header_row = [
                        Paragraph(f"<b>{xml_escape(h)}</b>", table_header_style) for h in headers
                    ]
                    table_data: list[list[Any]] = [header_row]
                    for fr in formatted_rows:
                        table_data.append(
                            [Paragraph(xml_escape(c_str), table_cell_style) for c_str in fr]
                        )

                    pdf_table = Table(table_data, colWidths=col_widths, repeatRows=1)
                    pdf_table.setStyle(
                        TableStyle(
                            [
                                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F4F4F5")),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                                ("TOPPADDING", (0, 0), (-1, -1), 4),
                                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E4E4E7")),
                                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ]
                        )
                    )
                    trailing_elements.append(pdf_table)
                    if blk.truncated:
                        trunc_msg = (
                            f"<i>Showing 25 of {blk.returned_row_count} rows (truncated).</i>"
                        )
                        trailing_elements.append(Paragraph(trunc_msg, meta_style))

            # Keep compact finding + table + chart together so charts stay with their findings
            if compact_table_rows <= 6 and (has_chart or compact_table_rows > 0):
                story.append(KeepTogether(lead_elements + trailing_elements))
            else:
                story.append(KeepTogether(lead_elements))
                for el in trailing_elements:
                    story.append(el)
            story.append(Spacer(1, 10))

        # E. Analysis Notes (Clarifications, Unsupported, Failed)
        if note_sections:
            story.append(Paragraph("Analysis Notes", h1_style))
            for sec in note_sections:
                note_elems: list[Any] = [Paragraph(xml_escape(sec.title), h2_style)]
                for blk in sec.blocks:
                    if isinstance(blk, ParagraphBlock):
                        note_elems.append(Paragraph(xml_escape(blk.text), note_style))
                story.append(KeepTogether(note_elems))
                story.append(Spacer(1, 4))

        # F. Methodology & Analytical Verification
        if doc.methodology:
            meth_elems: list[Any] = [
                Paragraph("Methodology & Analytical Verification", h1_style),
                Paragraph(xml_escape(doc.methodology.note), body_style),
            ]
            story.append(KeepTogether(meth_elems))
            story.append(Spacer(1, 8))

        # G. Evidence Appendix
        if doc.evidence_appendix:
            story.append(Paragraph("Evidence Appendix", h1_style))
            for ev in doc.evidence_appendix:
                fp_full = ev.result_fingerprint if ev.result_fingerprint else "None"
                v_stat = xml_escape(str(ev.verification_status or "unverified"))
                ev_text = (
                    f"<b>Request:</b> {xml_escape(ev.request_id)} &nbsp;|&nbsp; "
                    f"<b>Verification:</b> {v_stat} &nbsp;|&nbsp; "
                    f"<b>Fingerprint:</b> <code>{xml_escape(fp_full)}</code>"
                )
                story.append(Paragraph(ev_text, ev_header_style))
                if ev.executed_sql:
                    story.append(
                        Paragraph(
                            f"<b>SQL:</b> {xml_escape(ev.executed_sql)}",
                            sql_style,
                        )
                    )
                else:
                    story.append(
                        Paragraph(
                            "<i>SQL: Original execution SQL evidence is unavailable.</i>",
                            meta_style,
                        )
                    )

        pdf.build(story, onFirstPage=draw_page_decorations, onLaterPages=draw_page_decorations)
        return buffer.getvalue()
