import os
import io
import re
import copy
import base64
import json
import concurrent.futures
import time
import unicodedata
import traceback
from flask import Flask, render_template, request, jsonify, Response, send_file
from dotenv import load_dotenv
from groq import Groq

load_dotenv()

app = Flask(__name__)

GROQ_MODEL = "openai/gpt-oss-120b"

REPORT_TEMPLATES = {
    "event_report": "schema.html",
    "project_report": "project_schema.html",
    "rscoe_project_report": "rscoe_btech_project_report_template.html",
}

PROJECT_BASE_PROPERTIES = {
    "title": {"type": "string"},
    "project_type": {"type": "string"},
    "branch": {"type": "string"},
    "dep_name": {"type": "string"},
    "session": {"type": "string"},
    "professor_name": {"type": "string"},
    "professor_designation": {"type": "string"},
    "certificate_students_text": {"type": "string"},
    "students": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "reg_no": {"type": "string"},
                "roll_no": {"type": "string"},
            },
        },
    },
    "abstract_title": {"type": "string", "default": "ABSTRACT"},
    "abstract_content": {"type": "string"},
    "keywords": {"type": "string"},
    "chapter_1_title": {"type": "string"},
    "chapter_2_title": {"type": "string"},
    "chapter_3_title": {"type": "string"},
    "chapter_4_title": {"type": "string"},
    "chapter_5_title": {"type": "string"},
    "chapter_6_title": {"type": "string"},
    "references": {"type": "array", "items": {"type": "string"}},
}


def build_project_base_schema(schema_name, extra_properties=None, default_dep="Advance Computing"):
    """Build a uniform project report JSON schema with optional institution-specific properties."""
    properties = copy.deepcopy(PROJECT_BASE_PROPERTIES)
    properties["dep_name"]["default"] = default_dep
    if extra_properties:
        properties.update(copy.deepcopy(extra_properties))
    return {
        "name": schema_name,
        "strict": False,
        "schema": {
            "type": "object",
            "properties": properties,
            "required": ["title", "chapter_1_title"],
        },
    }


def _should_retry_chapters(existing_data):
    """Return True when existing_data contains any failed chapters ready for retry."""
    if not existing_data:
        return False
    return any(
        str(existing_data.get(f"chapter_{i}_content", "")).startswith("Content generation failed")
        for i in range(1, 7)
    )


def _generate_chapter_with_retry(client, chap_system_prompt, chap_prompt):
    """Generate a single chapter's HTML content with 3-attempt exponential backoff."""
    last_error = "Unknown error"
    for attempt in range(3):
        try:
            chap_resp = client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[
                    {"role": "system", "content": chap_system_prompt},
                    {"role": "user", "content": chap_prompt},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "chapter_content",
                        "strict": False,
                        "schema": {
                            "type": "object",
                            "properties": {"content": {"type": "string"}},
                            "required": ["content"],
                        },
                    },
                },
            )
            return json.loads(chap_resp.choices[0].message.content or "{}").get("content", "")
        except Exception as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
            last_error = str(e)
    raise Exception(last_error)


def run_parallel_chapters(client, result, description, chapter_fn):
    """Execute missing or failed chapter generation in parallel (up to 3 workers)."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        future_to_idx = {}
        for i in range(1, 7):
            chapter_title = result.get(f"chapter_{i}_title", f"CHAPTER {i}: CONTENT")
            content = str(result.get(f"chapter_{i}_content", ""))
            if not content or content.startswith("Content generation failed"):
                future_to_idx[
                    executor.submit(chapter_fn, client, result.get("title", ""), chapter_title, description)
                ] = i

        for future in concurrent.futures.as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                result[f"chapter_{idx}_content"] = future.result()
            except Exception as e:
                result[f"chapter_{idx}_content"] = f"Content generation failed for this section. Error: {str(e)}"
    return result


def generate_pce_project_report(client, description, existing_data=None, **_kwargs):
    """Generate a Poornima College of Engineering (PCE) multi-pass project report."""
    if _should_retry_chapters(existing_data):
        result = existing_data
    else:
        system_prompt_base = (
            "You are an expert academic project coordinator. "
            "Define the metadata, detailed abstract, references, and 6 relevant technical chapter titles for a dissertation. "
            "Tone: Formal and Academic. Format: JSON schema provided. "
            "You may use simple HTML for the abstract: <p> for paragraphs, <b> for bold, <i> for italics, and <ul>/<li> for lists if needed."
        )
        base_schema = build_project_base_schema("project_report_base_schema", default_dep="Advance Computing")
        prompt_base = (
            f"Create the foundation for an engineering dissertation based on this description: {description}. "
            "Provide descriptive metadata, an extensive multi-paragraph abstract, 5-8 IEEE references, "
            "and 6 technical chapter titles (starting with CHAPTER X: ...)."
        )
        response_base = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[
                {"role": "system", "content": system_prompt_base},
                {"role": "user", "content": prompt_base},
            ],
            response_format={"type": "json_schema", "json_schema": base_schema},
        )
        result = json.loads(response_base.choices[0].message.content or "{}")

    def pce_chapter(cli, project_title, chapter_title, desc):
        chap_system_prompt = (
            "You are a senior engineering student writing a highly detailed, professional project dissertation. "
            "Write extensive, multi-paragraph content for the requested chapter. "
            "Focus on technical depth, clear explanations, and academic rigor. "
            "You are encouraged to use simple HTML to structure your content: "
            "Use <p> for paragraphs, <b> for bold, <i> for italics, <ul>/<li> for bulleted lists, "
            "and <table>/<tr>/<td> for data or comparisons. No raw markdown. "
            "Do NOT use multiple <br> tags to simulate page breaks; the system will handle pagination. "
            "The report must feel long and comprehensive (equivalent to 3-4 pages per chapter)."
        )
        chap_prompt = (
            f"Write the complete, extremely detailed, multi-paragraph content for {chapter_title} "
            f"of the project: {project_title}. Context: {desc}"
        )
        return _generate_chapter_with_retry(cli, chap_system_prompt, chap_prompt)

    return run_parallel_chapters(client, result, description, pce_chapter)


def generate_rscoe_base_metadata(client, description):
    """Phase 1 generator for RSCOE (Pune): uniform metadata + RSCOE Black Book fields."""
    system_prompt = (
        "You are an expert B.Tech project guide at JSPM's Rajarshi Shahu College of Engineering (RSCOE), Pune, "
        "affiliated with Savitribai Phule Pune University (SPPU). "
        "Define the metadata, acknowledgement, detailed abstract, nomenclature, publications, IEEE references, "
        "and 6 structured B.Tech dissertation chapter titles. "
        "Tone: Formal Academic Engineering Dissertation. Format: JSON schema provided. "
        "Use simple HTML (<p>, <b>, <i>, <ul>/<li>) inside abstract_content and acknowledgement_content; no raw markdown. "
        "Return plain citation strings in references WITHOUT leading '[1]' numbering prefixes."
    )
    rscoe_extras = {
        "degree": {"type": "string", "default": "Bachelor of Technology"},
        "department_head_name": {"type": "string"},
        "department_head_designation": {"type": "string"},
        "project_coordinator_name": {"type": "string"},
        "director_name": {"type": "string"},
        "acknowledgement_content": {"type": "string"},
        "nomenclature": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "description": {"type": "string"},
                },
            },
        },
        "publications": {"type": "array", "items": {"type": "string"}},
    }
    schema = build_project_base_schema(
        "rscoe_project_report_base_schema",
        extra_properties=rscoe_extras,
        default_dep="Computer Engineering",
    )
    prompt = (
        f"Create the complete RSCOE Pune B.Tech dissertation foundation based on: {description}. "
        "Include uniform metadata (title, project_type='Project', branch, dep_name, session, professor_name, "
        "professor_designation, students), an acknowledgement thanking the guide, HOD, project coordinator, and Director at RSCOE, "
        "a comprehensive multi-paragraph abstract with keywords, 5-8 domain nomenclature symbols/abbreviations, "
        "5-8 IEEE references (plain text without [1] prefix), and 6 structured chapters "
        "(CHAPTER 1: INTRODUCTION, CHAPTER 2: LITERATURE SURVEY, CHAPTER 3: METHODOLOGY AND SYSTEM DESIGN, "
        "CHAPTER 4: IMPLEMENTATION AND ANALYSIS, CHAPTER 5: RESULTS AND DISCUSSION, CHAPTER 6: CONCLUSION AND FUTURE SCOPE)."
    )
    response = client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_schema", "json_schema": schema},
    )
    return json.loads(response.choices[0].message.content or "{}")


def generate_rscoe_chapter_content(client, project_title, chapter_title, description):
    """Phase 2 generator for an individual RSCOE B.Tech dissertation chapter."""
    chap_system_prompt = (
        "You are a final-year B.Tech engineering student at JSPM's RSCOE, Pune writing an SPPU-standard Black Book dissertation. "
        "Write deep, third-person, rigorous academic content for the requested chapter. "
        "Structure the chapter with clear numbered subsection headings using <h3> or <b>, <p> paragraphs, "
        "<ul>/<li> bullet points, and <table>/<tr>/<th>/<td> comparisons or specifications where relevant. "
        "Do NOT use raw markdown or multiple <br> tags for pagination. "
        "Ensure technical depth equivalent to 3-4 full dissertation pages."
    )
    chap_prompt = (
        f"Write comprehensive, technically detailed dissertation content for {chapter_title} "
        f"of the RSCOE B.Tech project titled '{project_title}'. Context: {description}"
    )
    return _generate_chapter_with_retry(client, chap_system_prompt, chap_prompt)


def _postprocess_rscoe_result(result):
    """Normalize RSCOE-specific fields to ensure clean rendering with uniform schema."""
    if not result.get("degree"):
        result["degree"] = "Bachelor of Technology"

    # Strip leading [1], [2] prefixes because the RSCOE template renders [{{ loop.index }}]
    refs = result.get("references") or []
    if isinstance(refs, list):
        result["references"] = [re.sub(r"^\[\d+\]\s*", "", str(r).strip()) for r in refs if str(r).strip()]

    # Ensure equal contribution split if students exist and contributions were not supplied
    students = result.get("students") or []
    if students and not result.get("contributions"):
        pct = round(100.0 / len(students), 1)
        result["contributions"] = [
            {"student_name": s.get("name", ""), "percentage": f"{pct}%"}
            for s in students
            if isinstance(s, dict) and s.get("name")
        ]
    return result


def generate_rscoe_project_report(client, description, existing_data=None, **_kwargs):
    """Orchestrate dedicated multi-pass generation for RSCOE Pune B.Tech Project Reports."""
    if _should_retry_chapters(existing_data):
        result = existing_data
    else:
        result = generate_rscoe_base_metadata(client, description)

    result = run_parallel_chapters(client, result, description, generate_rscoe_chapter_content)
    return _postprocess_rscoe_result(result)


def generate_event_report(client, description, event_category="technical", **_kwargs):
    """Generate a single-pass formal college event report."""
    system_prompts = {
        "cultural": "You are a professional report writer for a college cultural event. Write in a warm, lighthearted tone. MAINTAIN FORMALITY. JSON schema provided.",
        "sports": "You are a professional report writer for a college sports event. Focus on format, rules, and spirit. JSON schema provided.",
        "technical": "You are a professional report writer for a college technical event. Use precise terminology and emphasize innovation. JSON schema provided.",
    }
    system_prompt = system_prompts.get(event_category, system_prompts["technical"])

    json_schema = {
        "name": "full_event_report_schema",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "event_name": {"type": "string"},
                "event_date": {"type": "string"},
                "event_duration": {"type": "string"},
                "event_type": {"type": "string"},
                "organized_by": {"type": "string"},
                "coordinators": {"type": "string"},
                "learning_outcome_1": {"type": "string"},
                "learning_outcome_2": {"type": "string"},
                "learning_outcome_3": {"type": "string"},
                "learning_outcome_4": {"type": "string"},
                "introduction": {"type": "string"},
                "details_of_the_event": {"type": "string"},
                "description_of_the_event": {"type": "string"},
                "beneficiaries": {"type": "string"},
                "session_overview": {"type": "string"},
                "key_highlights": {"type": "array", "items": {"type": "string"}},
                "conclusion": {"type": "string"},
            },
            "required": [
                "event_name", "event_date", "event_duration", "event_type",
                "organized_by", "coordinators", "learning_outcome_1",
                "learning_outcome_2", "learning_outcome_3", "learning_outcome_4",
                "introduction", "details_of_the_event", "description_of_the_event",
                "beneficiaries", "session_overview", "key_highlights", "conclusion",
            ],
            "additionalProperties": False,
        },
    }

    prompt = f"Extract and professionally expand the following event description into a full formal event report JSON payload: {description}"
    response = client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}],
        response_format={"type": "json_schema", "json_schema": json_schema},
    )
    return json.loads(response.choices[0].message.content or "{}")


REPORT_GENERATORS = {
    "event_report": generate_event_report,
    "project_report": generate_pce_project_report,
    "rscoe_project_report": generate_rscoe_project_report,
}


def _resolve_rscoe_logo_url(data):
    """Return custom PNG/JPEG logo_url if provided, else auto-detect static/images/rscoe_logo.{png,jpg,jpeg}."""
    if data.get("logo_url"):
        return data["logo_url"]
    images_dir = os.path.join(app.static_folder, "images")
    for ext in ("png", "jpg", "jpeg"):
        candidate = f"rscoe_logo.{ext}"
        if os.path.exists(os.path.join(images_dir, candidate)):
            return f"/static/images/{candidate}"
    return ""


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/generate', methods=['POST'])
def generate_full_report():
    data = request.json or {}
    api_key = (data.get('api_key') or os.getenv('GROQ_API_KEY') or '').strip()
    description = data.get('description', '')
    if isinstance(description, str):
        description = unicodedata.normalize('NFKD', description)
    event_category = data.get('event_category', 'technical')
    report_format = data.get('report_format', 'event_report')

    if not api_key:
        return jsonify({'error': 'API Key is required'}), 400

    try:
        api_key.encode('ascii')
    except UnicodeEncodeError:
        return jsonify({'error': 'Invalid Groq API Key: The key contains non-ASCII characters or invalid text. Please check your API key in the Setup tab.'}), 400

    if len(api_key) > 120:
        return jsonify({'error': 'Invalid Groq API Key: The key is unusually long (>120 characters). It appears text or prompt content was accidentally pasted into the API key field. Please enter a valid Groq API key (starts with gsk_).'}), 400

    if not description or not description.strip():
        return jsonify({'error': 'Event description is required'}), 400

    generator = REPORT_GENERATORS.get(report_format)
    if not generator:
        return jsonify({'error': f'Unsupported report format: {report_format}'}), 400

    try:
        client = Groq(api_key=api_key)
        existing_data = data.get('existing_data')
        result = generator(
            client=client,
            description=description,
            event_category=event_category,
            existing_data=existing_data,
        )
        return jsonify(result)

    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/render', methods=['POST'])
def render_report_preview():
    data = dict(request.json or {})
    report_format = data.get('report_format', 'event_report')
    template = REPORT_TEMPLATES.get(report_format, 'schema.html')
    if report_format == 'rscoe_project_report':
        data['logo_url'] = _resolve_rscoe_logo_url(data)
    return render_template(template, **data)

from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.enum.section import WD_SECTION
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import html

BLOCK_HTML_TAGS = {"p", "div", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6"}


def _append_inline_nodes(element, paragraph, bold=False, italic=False, underline=False):
    """Recursively append inline HTML nodes into a python-docx paragraph without duplicating text."""
    for child in element.xpath("node()"):
        if isinstance(child, str):
            text = re.sub(r"\s+", " ", str(child))
            if not paragraph.runs or paragraph.runs[-1].text.endswith((" ", "\n")):
                text = text.lstrip()
            if text:
                run = paragraph.add_run(text)
                run.bold = bold
                run.italic = italic
                run.underline = underline
                run.font.name = "Times New Roman"
            continue

        if isinstance(child, html.HtmlElement):
            tag = child.tag.lower()
            if tag == "br":
                paragraph.add_run().add_break()
            elif tag in ("b", "strong"):
                _append_inline_nodes(child, paragraph, bold=True, italic=italic, underline=underline)
            elif tag in ("i", "em"):
                _append_inline_nodes(child, paragraph, bold=bold, italic=True, underline=underline)
            elif tag == "u":
                _append_inline_nodes(child, paragraph, bold=bold, italic=italic, underline=True)
            else:
                _append_inline_nodes(child, paragraph, bold=bold, italic=italic, underline=underline)


def _append_inline_html(paragraph, html_fragment):
    """Parse an inline HTML snippet safely into an existing paragraph."""
    if not html_fragment:
        return
    try:
        tree = html.fromstring(f"<span>{html_fragment}</span>")
        _append_inline_nodes(tree, paragraph)
    except Exception:
        paragraph.add_run(str(html_fragment))


def add_html_to_docx(html_content, doc_or_cell):
    """Parse HTML and add clean formatted elements to a python-docx document or table cell."""
    if not html_content:
        return

    try:
        tree = html.fromstring(f"<div>{html_content}</div>")
    except Exception:
        doc_or_cell.add_paragraph(str(html_content))
        return

    def has_block_children(el):
        return any(
            isinstance(c, html.HtmlElement) and c.tag.lower() in BLOCK_HTML_TAGS
            for c in el
        )

    def process_blocks(element, parent_docx):
        for child in element.xpath("node()"):
            if isinstance(child, str):
                text = re.sub(r"\s+", " ", str(child)).strip()
                if text:
                    if hasattr(parent_docx, "add_run"):
                        parent_docx.add_run(text)
                    elif hasattr(parent_docx, "add_paragraph"):
                        p = parent_docx.add_paragraph(text)
                        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                continue

            if not isinstance(child, html.HtmlElement):
                continue

            tag = child.tag.lower()
            if tag in ("p", "div"):
                if has_block_children(child):
                    process_blocks(child, parent_docx)
                else:
                    p = parent_docx.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                    _append_inline_nodes(child, p)
                    if not p.text.strip():
                        p._element.getparent().remove(p._element)

            elif tag in ("h1", "h2", "h3"):
                p = parent_docx.add_paragraph()
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                p.paragraph_format.space_before = Pt(8)
                p.paragraph_format.space_after = Pt(4)
                _append_inline_nodes(child, p, bold=True)
                for r in p.runs:
                    r.font.size = Pt(13)
                    r.font.color.rgb = RGBColor(31, 78, 121)

            elif tag in ("h4", "h5", "h6"):
                p = parent_docx.add_paragraph()
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                p.paragraph_format.space_before = Pt(6)
                p.paragraph_format.space_after = Pt(3)
                _append_inline_nodes(child, p, bold=True)

            elif tag == "br":
                if hasattr(parent_docx, "add_run"):
                    parent_docx.add_run().add_break()
                else:
                    parent_docx.add_paragraph()

            elif tag == "ul":
                for li in child.xpath("./li"):
                    p = parent_docx.add_paragraph(style="List Bullet")
                    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                    _append_inline_nodes(li, p)

            elif tag == "ol":
                for li in child.xpath("./li"):
                    p = parent_docx.add_paragraph(style="List Number")
                    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                    _append_inline_nodes(li, p)

            elif tag == "table":
                rows = child.xpath(".//tr")
                if rows:
                    max_cols = max((len(row.xpath("./td | ./th")) for row in rows), default=0)
                    if max_cols > 0:
                        table = parent_docx.add_table(rows=len(rows), cols=max_cols)
                        table.style = "Table Grid"
                        for r_idx, row in enumerate(rows):
                            for c_idx, cell in enumerate(row.xpath("./td | ./th")):
                                if c_idx < max_cols:
                                    cell_obj = table.cell(r_idx, c_idx)
                                    if has_block_children(cell):
                                        process_blocks(cell, cell_obj)
                                    else:
                                        cp = cell_obj.paragraphs[0]
                                        _append_inline_nodes(cell, cp, bold=(cell.tag.lower() == "th"))

            elif tag in ("b", "strong", "i", "em", "u", "span", "a", "code"):
                if hasattr(parent_docx, "add_run"):
                    _append_inline_nodes(child, parent_docx, bold=(tag in ("b", "strong")), italic=(tag in ("i", "em")), underline=(tag == "u"))
                else:
                    p = parent_docx.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                    _append_inline_nodes(child, p, bold=(tag in ("b", "strong")), italic=(tag in ("i", "em")), underline=(tag == "u"))
            else:
                process_blocks(child, parent_docx)

    process_blocks(tree, doc_or_cell)


RSCOE_BLUE = RGBColor(47, 84, 150)  # #2F5496 matching Final Project-1.pdf

_SECT_PR_AFTER_PGBORDERS = (
    "w:lnNumType", "w:pgNumType", "w:cols", "w:formProt", "w:vAlign",
    "w:noEndnote", "w:titlePg", "w:textDirection", "w:bidi", "w:rtlGutter", "w:docGrid",
)


def _set_page_border(section):
    """Apply a single 0.75pt black page border in strict ECMA-376 CT_SectPr order."""
    sectPr = section._sectPr
    for existing in sectPr.findall(qn("w:pgBorders")):
        sectPr.remove(existing)

    pgBorders = OxmlElement("w:pgBorders")
    pgBorders.set(qn("w:offsetFrom"), "page")
    for edge in ("top", "left", "bottom", "right"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "6")
        el.set(qn("w:space"), "24")
        el.set(qn("w:color"), "000000")
        pgBorders.append(el)

    insert_idx = len(sectPr)
    for idx, child in enumerate(sectPr):
        if child.tag in {qn(t) for t in _SECT_PR_AFTER_PGBORDERS}:
            insert_idx = idx
            break
    sectPr.insert(insert_idx, pgBorders)


def _configure_rscoe_section(section):
    """Configure A4 dimensions, RSCOE margins, and outer page border for a section."""
    section.page_width = Inches(8.27)
    section.page_height = Inches(11.69)
    section.top_margin = Inches(1.0)
    section.bottom_margin = Inches(1.1)
    section.left_margin = Inches(1.35)
    section.right_margin = Inches(0.8)
    _set_page_border(section)


def _add_page_number_field(paragraph):
    """Append a centered Word PAGE field using standard fldChar XML runs."""
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for fld_type, instr, placeholder in (
        ("begin", None, None),
        (None, " PAGE ", None),
        ("separate", None, None),
        (None, None, "1"),
        ("end", None, None),
    ):
        run = paragraph.add_run()
        run.font.name = "Times New Roman"
        run.font.size = Pt(11)
        if fld_type:
            el = OxmlElement("w:fldChar")
            el.set(qn("w:fldCharType"), fld_type)
            run._r.append(el)
        elif instr:
            el = OxmlElement("w:instrText")
            el.set(qn("xml:space"), "preserve")
            el.text = instr
            run._r.append(el)
        elif placeholder:
            run.text = placeholder


def _add_rscoe_running_header_footer(doc, section, title, session):
    """Configure running header (Title | ACADEMIC YEAR) and centered PAGE footer for body pages."""
    section.header.is_linked_to_previous = False
    section.footer.is_linked_to_previous = False

    hp = section.header.paragraphs[0]
    hp.style = doc.styles["Normal"]
    hp.paragraph_format.tab_stops.clear_all()
    hp.paragraph_format.tab_stops.add_tab_stop(Inches(6.12), WD_TAB_ALIGNMENT.RIGHT)
    r_left = hp.add_run(f"{title}\t")
    r_left.font.name = "Times New Roman"
    r_left.font.size = Pt(9.5)
    r_right = hp.add_run(f"ACADEMIC YEAR {session}")
    r_right.font.name = "Times New Roman"
    r_right.font.size = Pt(9.5)

    fp = section.footer.paragraphs[0]
    fp.style = doc.styles["Normal"]
    _add_page_number_field(fp)


def _add_styled_p(
    doc,
    text="",
    align=WD_ALIGN_PARAGRAPH.LEFT,
    bold=False,
    italic=False,
    underline=False,
    size_pt=12,
    color=None,
    space_before=0,
    space_after=4,
    first_line_indent_in=0,
):
    """Add a formatted Times New Roman paragraph concisely."""
    p = doc.add_paragraph()
    p.alignment = align
    p.paragraph_format.space_before = Pt(space_before)
    p.paragraph_format.space_after = Pt(space_after)
    if first_line_indent_in:
        p.paragraph_format.first_line_indent = Inches(first_line_indent_in)
    if text:
        r = p.add_run(text)
        r.bold = bold
        r.italic = italic
        r.underline = underline
        r.font.name = "Times New Roman"
        r.font.size = Pt(size_pt)
        if color is not None:
            r.font.color.rgb = color
    return p


def _add_rscoe_blue_heading(doc, text, size_pt=16, space_after=14):
    """Add centered bold RSCOE steel-blue (#2F5496) heading."""
    return _add_styled_p(
        doc,
        text,
        align=WD_ALIGN_PARAGRAPH.CENTER,
        bold=True,
        size_pt=size_pt,
        color=RSCOE_BLUE,
        space_after=space_after,
    )


def _resolve_rscoe_logo_stream(data):
    """Resolve RSCOE cover logo into a PNG/JPEG BytesIO stream from uploaded data-URI or static file."""
    logo_url = data.get("logo_url") or ""
    if isinstance(logo_url, str) and logo_url.startswith("data:image/"):
        header, _, encoded = logo_url.partition(",")
        if encoded and any(fmt in header.lower() for fmt in ("image/png", "image/jpeg", "image/jpg")):
            try:
                return io.BytesIO(base64.b64decode(encoded))
            except Exception:
                pass
    if isinstance(logo_url, str) and logo_url.startswith("/static/") and logo_url.lower().endswith((".png", ".jpg", ".jpeg")):
        rel = logo_url[len("/static/"):].lstrip("/")
        disk_path = os.path.join(app.static_folder, *rel.split("/"))
        if os.path.exists(disk_path):
            with open(disk_path, "rb") as f:
                return io.BytesIO(f.read())
    images_dir = os.path.join(app.static_folder, "images")
    for ext in ("png", "jpg", "jpeg"):
        candidate = os.path.join(images_dir, f"rscoe_logo.{ext}")
        if os.path.exists(candidate):
            with open(candidate, "rb") as f:
                return io.BytesIO(f.read())
    return None


def _add_bordered_table(doc, headers, rows, col_center_all=True):
    """Create a Table Grid table with bold centered header cells."""
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    hdr_cells = table.rows[0].cells
    for idx, hdr in enumerate(headers):
        p = hdr_cells[idx].paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(str(hdr))
        r.bold = True
        r.font.name = "Times New Roman"
        r.font.size = Pt(11.5)
    for row_vals in rows:
        cells = table.add_row().cells
        for idx, val in enumerate(row_vals):
            p = cells[idx].paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER if (col_center_all or idx == 0) else WD_ALIGN_PARAGRAPH.LEFT
            r = p.add_run(str(val if val is not None else ""))
            r.font.name = "Times New Roman"
            r.font.size = Pt(11.5)
    return table


def _add_rscoe_cover_page(doc, data, students, title, project_type, degree, branch, dep_name, session, guide, logo_bytes):
    """Render one full RSCOE cover page (used for both Outer Cover and Inner Cover)."""
    _add_styled_p(doc, f"A {project_type.upper()} REPORT ON", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=13, space_after=10)
    _add_styled_p(doc, title.upper(), WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=17, space_after=12)

    submitted_lines = [
        "SUBMITTED TO",
        "JSPM’S RAJARSHI SHAHU COLLEGE OF ENGINEERING",
        "(AN INSTITUTE AFFILIATED TO THE SAVITRIBAI PHULE",
        "PUNE UNIVERSITY, PUNE)",
        "IN THE PARTIAL FULFILLMENT OF THE REQUIREMENTS",
        "FOR THE AWARD OF",
    ]
    for line in submitted_lines:
        _add_styled_p(doc, line, WD_ALIGN_PARAGRAPH.CENTER, size_pt=11.5, space_after=2)

    _add_styled_p(doc, degree, WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=16, space_before=6, space_after=2)
    _add_styled_p(doc, "in", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=2)
    _add_styled_p(doc, branch, WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=16, space_after=10)

    _add_styled_p(doc, "By", WD_ALIGN_PARAGRAPH.CENTER, bold=True, italic=True, size_pt=11.5, space_after=4)
    for student in students:
        prn_val = student.get("reg_no") or student.get("prn") or ""
        label = f"{str(student.get('name', '')).upper()} ({prn_val})" if prn_val else str(student.get("name", "")).upper()
        _add_styled_p(doc, label, WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=11.5, space_after=2)

    inserted_logo = False
    if logo_bytes is not None:
        try:
            logo_bytes.seek(0)
            p_logo = doc.add_paragraph()
            p_logo.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p_logo.paragraph_format.space_before = Pt(8)
            p_logo.paragraph_format.space_after = Pt(8)
            p_logo.add_run().add_picture(logo_bytes, width=Inches(1.25))
            inserted_logo = True
        except Exception:
            inserted_logo = False
    if not inserted_logo:
        _add_styled_p(doc, "[COLLEGE LOGO]", WD_ALIGN_PARAGRAPH.CENTER, size_pt=10, space_before=12, space_after=12)

    _add_styled_p(doc, "under the guidance of", WD_ALIGN_PARAGRAPH.CENTER, size_pt=11.5, space_after=2)
    _add_styled_p(doc, guide, WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=10)

    _add_styled_p(doc, f"Department of {dep_name}", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=2)
    _add_styled_p(doc, "JSPM’s Rajarshi Shahu College of Engineering", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=2)
    _add_styled_p(doc, "Tathawade, Pune 411033 (India)", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=13, space_after=2)
    _add_styled_p(doc, "(An Autonomous Institute Affiliated to Savitribai Phule Pune University, Pune)", WD_ALIGN_PARAGRAPH.CENTER, size_pt=10.5, space_after=4)
    _add_styled_p(doc, f"Year {session}", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=6)
    copyright_yr = data.get("copyright_year") or session
    _add_styled_p(doc, f"© JSPM’s Rajarshi Shahu College of Engineering {copyright_yr}", WD_ALIGN_PARAGRAPH.CENTER, size_pt=10, space_after=0)


def export_rscoe_project_docx(doc, data):
    """Build a complete RSCOE B.Tech Project Report Word document matching Final Project-1.pdf."""
    title = data.get("title") or "[PROJECT TITLE]"
    project_type = data.get("project_type") or "Project"
    degree = data.get("degree") or "Bachelor of Technology"
    branch = data.get("branch") or "Computer Engineering"
    dep_name = data.get("dep_name") or data.get("department") or branch
    session = data.get("session") or data.get("academic_year") or "2025-26"
    guide = data.get("professor_name") or data.get("project_guide_name") or "__________________________"
    guide_desig = data.get("professor_designation") or data.get("project_guide_designation") or "Project Guide"
    students = data.get("students") or []
    logo_bytes = _resolve_rscoe_logo_stream(data)

    # Section 0 (Frontmatter pages 1-5: no header, no page number)
    front_section = doc.sections[0]
    _configure_rscoe_section(front_section)

    # Page 1: Outer Cover
    _add_rscoe_cover_page(doc, data, students, title, project_type, degree, branch, dep_name, session, guide, logo_bytes)
    doc.add_page_break()

    # Page 2: Inner Cover
    _add_rscoe_cover_page(doc, data, students, title, project_type, degree, branch, dep_name, session, guide, logo_bytes)
    doc.add_page_break()

    # Page 3: Declaration
    _add_styled_p(doc, "JSPM’s Rajarshi Shahu College of Engineering, Pune", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=2)
    _add_styled_p(doc, f"Department of {dep_name}", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=13, space_after=14)
    _add_styled_p(doc, "Declaration", WD_ALIGN_PARAGRAPH.CENTER, bold=True, underline=True, size_pt=15, space_after=16)

    decl_p = _add_styled_p(doc, "", WD_ALIGN_PARAGRAPH.JUSTIFY, first_line_indent_in=0.35, space_after=14)
    decl_p.add_run(f"We, the students of B.Tech final year ({branch}), hereby declare that this project work titled “")
    r_title = decl_p.add_run(title.upper())
    r_title.bold = True
    decl_p.add_run(
        f"” is carried out by us in the Department of {dep_name} of JSPM’s Rajarshi Shahu College of Engineering, Pune. "
        "The work is original and has not been submitted earlier, whole or in part, for the award of any degree/diploma at this or any other Institution/University."
    )

    decl_rows = [
        [f"{idx:02d}", s.get("reg_no") or s.get("prn") or "", str(s.get("name", "")).upper(), ""]
        for idx, s in enumerate(students, 1)
    ] or [["01", "", "", ""]]
    _add_bordered_table(doc, ["Sr. No", "PRN", "Names", "Signature"], decl_rows, col_center_all=True)
    _add_styled_p(doc, f"Date: {data.get('declaration_date') or '____________________'}", space_before=16)
    doc.add_page_break()

    # Page 4: Certificate
    _add_styled_p(doc, "JSPM’s Rajarshi Shahu College of Engineering, Pune", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=14, space_after=2)
    _add_styled_p(doc, f"Department of {dep_name}", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=13, space_after=14)
    _add_styled_p(doc, "Certificate", WD_ALIGN_PARAGRAPH.CENTER, bold=True, underline=True, size_pt=15, space_after=16)

    student_names = ", ".join(str(s.get("name", "")).upper() for s in students if s.get("name")) or "[STUDENTS]"
    cert_p = _add_styled_p(doc, "", WD_ALIGN_PARAGRAPH.JUSTIFY, first_line_indent_in=0.35, space_after=24)
    cert_p.add_run("This is to certify that the project titled “")
    rt = cert_p.add_run(title.upper())
    rt.bold = True
    cert_p.add_run("”, submitted by ")
    rs = cert_p.add_run(student_names)
    rs.bold = True
    cert_p.add_run(
        f" in partial fulfillment of the requirements for the award of the degree of {degree} in {branch}, "
        "JSPM’s Rajarshi Shahu College of Engineering, Pune. The work is comprehensive, complete, and fit for final evaluation."
    )

    hod_name = data.get("department_head_name") or "__________________________"
    hod_desig = data.get("department_head_designation") or f"Head, Department of {dep_name}"
    coord_name = data.get("project_coordinator_name") or "__________________________"
    director_name = data.get("director_name") or "__________________________"

    sig_table = doc.add_table(rows=2, cols=2)
    sig_entries = [
        (0, 0, guide, f"{guide_desig}, Dept. of {dep_name}, RSCOE, Pune"),
        (0, 1, hod_name, hod_desig),
        (1, 0, coord_name, "Project Coordinator"),
        (1, 1, director_name, "Director, RSCOE"),
    ]
    for r_idx, c_idx, name_line, role_line in sig_entries:
        cell_p = sig_table.cell(r_idx, c_idx).paragraphs[0]
        cell_p.paragraph_format.space_before = Pt(28)
        cell_p.paragraph_format.space_after = Pt(12)
        rn = cell_p.add_run(f"{name_line}\n")
        rn.bold = True
        cell_p.add_run(role_line)

    _add_styled_p(doc, "Place: Tathawade, Pune", space_before=24, space_after=4)
    _add_styled_p(doc, f"Date: {data.get('certificate_date') or '____________________'}")
    doc.add_page_break()

    # Page 5: Examiner's Approval
    _add_styled_p(doc, title.upper(), WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=15, space_before=10, space_after=24)
    _add_styled_p(doc, "Examiner’s Approval", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=13, space_after=20)
    _add_styled_p(doc, degree, WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=12, space_after=8)
    _add_styled_p(doc, f"Academic Year {session}", WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=12, space_after=32)

    _add_styled_p(doc, "Examiner’s:", space_after=8)
    _add_styled_p(doc, "    1. External Examiner: .........................................................", space_after=8)
    _add_styled_p(doc, "    2. Internal Examiner: ..........................................................", space_after=28)
    _add_styled_p(doc, f"DATE: {data.get('certificate_date') or '____________________'}", space_after=6)
    _add_styled_p(doc, "PLACE: TATHAWADE, PUNE", space_after=28)
    for s in students:
        prn_val = s.get("reg_no") or s.get("prn") or ""
        lbl = f"{str(s.get('name', '')).upper()} ({prn_val})" if prn_val else str(s.get("name", "")).upper()
        _add_styled_p(doc, lbl, bold=True, space_after=3)

    # Section 1 (Page 6+: running header + centered page number footer)
    body_section = doc.add_section(WD_SECTION.NEW_PAGE)
    _configure_rscoe_section(body_section)
    _add_rscoe_running_header_footer(doc, body_section, title, session)

    # Acknowledgement
    ack = data.get("acknowledgement_content")
    if ack:
        _add_rscoe_blue_heading(doc, "ACKNOWLEDGEMENT")
        add_html_to_docx(ack, doc)
        for s in students:
            prn_val = s.get("reg_no") or s.get("prn") or ""
            lbl = f"{str(s.get('name', '')).upper()} ({prn_val})" if prn_val else str(s.get("name", "")).upper()
            _add_styled_p(doc, lbl, bold=True, space_before=4, space_after=2)
        doc.add_page_break()

    # Abstract
    _add_rscoe_blue_heading(doc, str(data.get("abstract_title") or "ABSTRACT").upper())
    add_html_to_docx(data.get("abstract_content", ""), doc)
    if data.get("keywords"):
        kp = _add_styled_p(doc, "", WD_ALIGN_PARAGRAPH.JUSTIFY, space_before=8)
        rk = kp.add_run("Keywords: ")
        rk.bold = True
        rk.italic = True
        kp.add_run(data.get("keywords", ""))
    doc.add_page_break()

    # List of Figures
    _add_rscoe_blue_heading(doc, "LIST OF FIGURES")
    fig_rows = [
        [f.get("number") or idx, f.get("title", ""), f.get("page", "")]
        for idx, f in enumerate(data.get("figures") or [], 1)
    ] or [["1", "", ""], ["2", "", ""]]
    _add_bordered_table(doc, ["FIGURES", "TITLE", "PAGES"], fig_rows)
    doc.add_page_break()

    # List of Tables
    _add_rscoe_blue_heading(doc, "LIST OF TABLES")
    tbl_rows = [
        [t.get("number") or idx, t.get("title", ""), t.get("page", "")]
        for idx, t in enumerate(data.get("tables") or [], 1)
    ] or [["1", "", ""], ["2", "", ""]]
    _add_bordered_table(doc, ["TABLE", "TITLE", "PAGES"], tbl_rows)
    doc.add_page_break()

    # Nomenclature (when present)
    nomenclature = data.get("nomenclature") or []
    if nomenclature:
        _add_rscoe_blue_heading(doc, "NOMENCLATURE")
        nom_rows = [[idx, n.get("symbol", ""), n.get("description", "")] for idx, n in enumerate(nomenclature, 1)]
        _add_bordered_table(doc, ["Sr. No.", "Symbol / Abbreviation", "Description"], nom_rows, col_center_all=False)
        doc.add_page_break()

    # List of Publications
    _add_rscoe_blue_heading(doc, "LIST OF PUBLICATIONS")
    pubs = data.get("publications") or []
    if pubs:
        for idx, pub in enumerate(pubs, 1):
            p = _add_styled_p(doc, f"{idx}. ", WD_ALIGN_PARAGRAPH.JUSTIFY, space_after=6)
            _append_inline_html(p, str(pub))
    else:
        _add_styled_p(doc, "No publications listed.", space_after=6)
    doc.add_page_break()

    # Index
    _add_rscoe_blue_heading(doc, "INDEX")
    chapters_list = data.get("chapters") or []
    index_content = data.get("index_content")
    index_entries = data.get("index_entries") or []
    if index_content:
        add_html_to_docx(index_content, doc)
    elif index_entries:
        custom_rows = [[e.get("sr_no", ""), e.get("title", ""), e.get("page", "")] for e in index_entries]
        _add_bordered_table(doc, ["Sr.No.", "Description", "Page no."], custom_rows, col_center_all=False)
    else:
        index_rows = [
            ["", "Cover page", ""],
            ["", "Declaration", ""],
            ["", "Certificate", ""],
            ["", data.get("abstract_title") or "Abstract", "I"],
            ["", "List of Tables", "II"],
            ["", "List of Figures", "III"],
            ["", "List of Publication", "IV"],
        ]
        if chapters_list:
            for idx, ch in enumerate(chapters_list, 1):
                index_rows.append([f"Chapter-{idx}", ch.get("title", ""), ""])
        else:
            for idx in range(1, 7):
                ct = data.get(f"chapter_{idx}_title")
                if ct:
                    desc_title = ct.split(":", 1)[1].strip() if ":" in ct else ct
                    index_rows.append([f"Chapter-{idx}", desc_title, ""])
        index_rows.extend([["", "References", ""], ["", "Plagiarism Report", ""], ["", "Group Contribution Report", ""]])
        _add_bordered_table(doc, ["Sr.No.", "Description", "Page no."], index_rows, col_center_all=False)
    doc.add_page_break()

    # Chapters
    if chapters_list:
        for ch in chapters_list:
            _add_rscoe_blue_heading(doc, f"{ch.get('number', '')}\n{ch.get('title', '')}".strip())
            add_html_to_docx(ch.get("content", ""), doc)
            doc.add_page_break()
    else:
        for idx in range(1, 7):
            ct = data.get(f"chapter_{idx}_title")
            cc = data.get(f"chapter_{idx}_content", "")
            if ct:
                if ":" in ct:
                    p1, p2 = ct.split(":", 1)
                    heading_txt = f"{p1.strip().replace(' ', ' – ')}\n{p2.strip()}"
                else:
                    heading_txt = ct
                _add_rscoe_blue_heading(doc, heading_txt)
                add_html_to_docx(cc, doc)
                doc.add_page_break()

    # Annexures
    for annex in data.get("annexures") or []:
        _add_rscoe_blue_heading(doc, str(annex.get("title", "")).upper())
        add_html_to_docx(annex.get("content", ""), doc)
        doc.add_page_break()

    # References
    _add_rscoe_blue_heading(doc, "REFERENCES")
    for idx, ref in enumerate(data.get("references") or [], 1):
        p = _add_styled_p(doc, f"[{idx}] ", WD_ALIGN_PARAGRAPH.JUSTIFY, space_after=6)
        _append_inline_html(p, str(ref))
    doc.add_page_break()

    # Plagiarism Report
    _add_rscoe_blue_heading(doc, "PLAGIARISM REPORT")
    if data.get("plagiarism_report_content"):
        add_html_to_docx(data["plagiarism_report_content"], doc)
    else:
        _add_styled_p(doc, "[Insert the plagiarism report here.]", WD_ALIGN_PARAGRAPH.CENTER, space_before=40)
    doc.add_page_break()

    # Group Contribution Report
    _add_rscoe_blue_heading(doc, "GROUP CONTRIBUTION REPORT")
    _add_styled_p(
        doc,
        "The successful completion of this project was made possible through the dedicated efforts, "
        "teamwork, and coordination of all group members. The individual contributions of each member are presented below:",
        WD_ALIGN_PARAGRAPH.JUSTIFY,
        space_after=10,
    )
    contributions = data.get("contributions") or []
    if not contributions and students:
        eq_pct = round(100.0 / len(students), 1)
        contributions = [{"student_name": s.get("name", ""), "percentage": f"{eq_pct}%"} for s in students if s.get("name")]

    for c in contributions:
        _add_styled_p(doc, f"{c.get('student_name', '')} ({c.get('percentage', '')})-", bold=True, space_after=4)

    _add_styled_p(doc, "[Contribution of Group Members Pie Chart Placeholder]", WD_ALIGN_PARAGRAPH.CENTER, space_before=24, space_after=24)
    if contributions:
        contrib_rows = [[idx, c.get("student_name", ""), c.get("percentage", "")] for idx, c in enumerate(contributions, 1)]
        _add_bordered_table(doc, ["Sr. No.", "Student Name", "Contribution (%)"], contrib_rows, col_center_all=False)


@app.route('/export-docx', methods=['POST'])
def export_docx():
    data = request.json or {}
    report_format = data.get('report_format', 'event_report')
    doc = Document()
    
    # Global Style Settings
    style = doc.styles['Normal']
    font = style.font
    font.name = 'Times New Roman'
    font.size = Pt(12)
    
    # Heading Styles to Black
    for style_name in ['Heading 1', 'Heading 2']:
        h_style = doc.styles[style_name]
        h_font = h_style.font
        h_font.name = 'Times New Roman'
        h_font.color.rgb = RGBColor(0, 0, 0)
        h_font.bold = True
        if style_name == 'Heading 1':
            h_font.size = Pt(16)
        else:
            h_font.size = Pt(14)

    if report_format == 'rscoe_project_report':
        report_name = data.get('title') or 'RSCOE_Project_Report'
        export_rscoe_project_docx(doc, data)

    elif report_format == 'project_report':
        report_name = data.get('title') or 'Project_Report'
        
        # Configure Footer for all pages except the first
        section = doc.sections[0]
        section.different_first_page_header_footer = True
        footer = section.footer
        footer_p = footer.paragraphs[0]
        footer_p.text = f"Department of {data.get('dep_name', 'Advance Computing')}, Poornima College of Engineering"
        footer_p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        
        # --- COVER PAGE ---
        title_p = doc.add_paragraph()
        title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = title_p.add_run(data.get('title', '[TITLE]').upper())
        run.bold = True
        run.font.size = Pt(16)
        
        type_p = doc.add_paragraph()
        type_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        type_p.add_run(f"A {data.get('project_type', '[Type]')} Report submitted in partial fulfilment of the requirements of")
        
        degree_p = doc.add_paragraph()
        degree_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        degree_p.add_run("The award of the degree of")
        
        btech_p = doc.add_paragraph()
        btech_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = btech_p.add_run("Bachelor of Technology")
        run.bold = True
        run.font.size = Pt(14)
        
        in_p = doc.add_paragraph()
        in_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        in_p.add_run("in")
        
        branch_p = doc.add_paragraph()
        branch_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = branch_p.add_run(data.get('branch', '[Branch]'))
        run.bold = True
        run.font.size = Pt(14)
        
        by_p = doc.add_paragraph()
        by_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        by_p.add_run("by")
        
        for student in data.get('students', []):
            sp = doc.add_paragraph()
            sp.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = sp.add_run(f"{student.get('name')}, Reg No: {student.get('reg_no')}")
            run.bold = True
            
        guide_p = doc.add_paragraph("Under the guidance of")
        guide_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        
        prof_p = doc.add_paragraph()
        prof_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = prof_p.add_run(data.get('professor_name', '[Professor Name]'))
        run.bold = True
        
        doc.add_paragraph(data.get('professor_designation', 'Assistant Professor')).alignment = WD_ALIGN_PARAGRAPH.CENTER
        doc.add_paragraph("Department of Advance Computing").alignment = WD_ALIGN_PARAGRAPH.CENTER
        
        # Logo
        logo_path = os.path.join(app.static_folder, 'images', 'pce_logo.jpg')
        if os.path.exists(logo_path):
            doc.add_picture(logo_path, width=Inches(1.2))
            last_p = doc.paragraphs[-1]
            last_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            
        doc.add_paragraph(f"(Session {data.get('session', '2025-26')})").alignment = WD_ALIGN_PARAGRAPH.CENTER
        doc.add_paragraph("Department of Advance Computing").alignment = WD_ALIGN_PARAGRAPH.CENTER
        doc.add_paragraph("Poornima College of Engineering").alignment = WD_ALIGN_PARAGRAPH.CENTER
        doc.add_paragraph("ISI-6, RIICO Institutional Area, Sitapura, Jaipur – 302022").alignment = WD_ALIGN_PARAGRAPH.CENTER
        
        doc.add_page_break() # Break after Cover Page
        
        # --- CERTIFICATES ---
        doc.add_heading('DEPARTMENT CERTIFICATE', level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        cert_p = doc.add_paragraph("This is to certify that ")
        cert_p.add_run(data.get('certificate_students_text', '[Students]')).bold = True
        cert_p.add_run(" of the IV semester Department of Advance Computing, has submitted this Project report entitled ")
        cert_p.add_run(data.get('title', '[Title]')).bold = True
        cert_p.add_run(f" under the supervision of {data.get('professor_name')}, {data.get('professor_designation')}, Department of Advance Computing, working in division of Advance Computing as per the requirements of the Bachelor of Technology program at Poornima College of Engineering, Jaipur affiliated by Rajasthan Technical University.")
        
        doc.add_paragraph()
        doc.add_paragraph("Dr. Amol Saxena").bold = True
        doc.add_paragraph("Head, Department of Advanced Computing")
        
        doc.add_page_break() # Break after Dept Certificate
        
        doc.add_heading("CANDIDATE'S DECLARATION", level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        decl_p = doc.add_paragraph("We hereby declare that the work which is being presented in this project report entitled ")
        decl_p.add_run(data.get('title', '[Title]')).bold = True
        decl_p.add_run(" in the partial fulfilment for the award of the Degree of Bachelor of Technology in CSE(Cyber Security), submitted in the Department of Advanced Computing, Poornima College of Engineering, Jaipur, is an authentic record of our work done during the period from ")
        decl_p.add_run(data.get('session', '[Session]')).bold = True
        decl_p.add_run(f" under the supervision and guidance of {data.get('professor_name')}, {data.get('professor_designation')}, Department of Advanced Computing.")
        doc.add_paragraph("We have not submitted the matter embodied in this project report for the award of any other degree.")
        
        doc.add_paragraph()
        for student in data.get('students', []):
            doc.add_paragraph(f"Name of Candidate: {student.get('name')}")
            doc.add_paragraph(f"Registration no: {student.get('reg_no')}")
            doc.add_paragraph()

        doc.add_page_break() # Break after Candidate Declaration
        
        doc.add_heading("SUPERVISOR'S CERTIFICATE", level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        doc.add_paragraph("This is to certify that, to the best of my knowledge, the candidate's above statement is correct.")
        doc.add_paragraph()
        doc.add_paragraph(data.get('professor_name', '[Professor Name]')).bold = True
        doc.add_paragraph(data.get('professor_designation', '[Designation]'))
        doc.add_paragraph("Department of Advanced Computing")
        
        doc.add_page_break() # Break after Supervisor Certificate
        
        doc.add_heading("ACKNOWLEDGEMENT", level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        ack_p = doc.add_paragraph("We would like to convey our profound sense of reverence and admiration to my supervisor, ")
        ack_p.add_run(f"{data.get('professor_name')}, {data.get('professor_designation')} in the Department of Advance Computing at Poornima College of Engineering").bold = True
        ack_p.add_run(", for their intense concern, attention, priceless direction, guidance, and encouragement throughout this research work.")
        
        doc.add_paragraph("We are grateful to Dr. Mahesh Bundele, Principal & Director, and Dr. Pankaj Dhemla, Vice-Principal of Poornima College of Engineering, for providing the necessary resources and a conducive environment to carry out this project.")
        doc.add_paragraph("Our special heartfelt gratitude goes to Dr. Amol Saxena, HOD, and Dr. Kamlesh Gautam, Dy. HOD, Department of Advanced Computing, for unvarying support, guidance, and motivation during this project work.")
        doc.add_paragraph("We would like to express our deep sense of gratitude towards the management of Poornima College of Engineering, including Shri Shashikant Singhi, Chairman, Poornima Group, Mr. M. K. M. Shah, Director General, Poornima Group, and Ar. Rahul Singhi, Director of Poornima Group, for providing all the necessary resources and facilities required to complete this project.")
        doc.add_paragraph("We would like to take the opportunity to express our thanks to all faculty members of the Department for their kind support, technical guidance, and inspiration throughout the course.")
        doc.add_paragraph("We are also thankful to the non-teaching staff of the department for their support in the preparation of this dissertation work.")
        doc.add_paragraph("We are deeply thankful to my parents and all other family members for their blessings and inspiration. Last, but not least, we would like to give special thanks to God who enabled me to complete my dissertation on time.")
        
        doc.add_paragraph()
        for student in data.get('students', []):
            doc.add_paragraph(f"{student.get('name')}, Department of Advanced Computing, {student.get('roll_no')}").bold = True

        doc.add_page_break() # Break after Acknowledgement
        
        doc.add_heading("TABLE OF CONTENTS", level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        toc_table = doc.add_table(rows=1, cols=2)
        toc_table.cell(0, 0).text = "Contents"
        toc_table.cell(0, 1).text = "Page No."
        toc_table.cell(0, 1).paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
        
        toc_items = [
            (data.get('abstract_title', 'ABSTRACT'), "1"),
            (f"CHAPTER 1: {data.get('chapter_1_title')}", "2"),
            (f"CHAPTER 2: {data.get('chapter_2_title')}", "3"),
            (f"CHAPTER 3: {data.get('chapter_3_title')}", "4"),
            (f"CHAPTER 4: {data.get('chapter_4_title')}", "5"),
            (f"CHAPTER 5: {data.get('chapter_5_title')}", "6"),
            (f"CHAPTER 6: {data.get('chapter_6_title')}", "7"),
            ("REFERENCES", "8")
        ]
        for item, page in toc_items:
            row = toc_table.add_row().cells
            row[0].text = item
            row[1].text = page
            row[1].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
            
        doc.add_page_break()
        
        doc.add_heading("LIST OF FIGURES", level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        fig_table = doc.add_table(rows=1, cols=4)
        fig_table.style = 'Table Grid'
        hdr = fig_table.rows[0].cells
        hdr[0].text = "S. No."
        hdr[1].text = "Fig. No."
        hdr[2].text = "Description"
        hdr[3].text = "Page No."
        for i in range(2): fig_table.add_row() # Placeholder rows

        doc.add_page_break()

        doc.add_heading("LIST OF ACRONYMS", level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        acr_table = doc.add_table(rows=1, cols=3)
        acr_table.style = 'Table Grid'
        hdr = acr_table.rows[0].cells
        hdr[0].text = "Serial Number"
        hdr[1].text = "ACRONYM"
        hdr[2].text = "FULL FORM"
        for i in range(2): acr_table.add_row() # Placeholder rows
        
        doc.add_page_break()
        
        # --- ABSTRACT ---
        doc.add_heading(data.get('abstract_title', 'ABSTRACT'), level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        add_html_to_docx(data.get('abstract_content', ''), doc)
        doc.add_paragraph(f"Keywords: {data.get('keywords', '')}")
        
        doc.add_page_break() # Break after Keywords (before chapters)
        
        # --- CHAPTERS ---
        for i in range(1, 7):
            title = data.get(f'chapter_{i}_title')
            content = data.get(f'chapter_{i}_content', '')
            if title:
                doc.add_heading(title, level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
                add_html_to_docx(content, doc)
                doc.add_page_break()
                
        # --- REFERENCES ---
        doc.add_heading('REFERENCES', level=1).alignment = WD_ALIGN_PARAGRAPH.CENTER
        for ref in data.get('references', []):
            doc.add_paragraph(ref, style='List Bullet')

    else:
        # --- EVENT REPORT ---
        report_name = data.get('event_name') or 'Event_Report'
        
        # Header Image
        header_path = os.path.join(app.static_folder, 'images', 'header.jpg')
        if os.path.exists(header_path):
            doc.add_picture(header_path, width=Inches(6))
            doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER

        doc.add_paragraph("A report on").alignment = WD_ALIGN_PARAGRAPH.CENTER
        title_p = doc.add_paragraph()
        title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = title_p.add_run(data.get('event_name', '').upper())
        run.bold = True
        run.underline = True
        
        details = [
            ("NAME OF THE EVENT:", data.get('event_name')),
            ("DATE AND DURATION:", f"{data.get('event_date')} - {data.get('event_duration')}"),
            ("TYPE OF ACTIVITY:", data.get('event_type')),
            ("ORGANIZED BY:", data.get('organized_by')),
            ("COORDINATORS:", data.get('coordinators', '').replace('<br>', '\n'))
        ]
        
        for label, val in details:
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = p.add_run(label)
            run.bold = True
            p.add_run(f" {val}")

        doc.add_page_break()
        
        # Outcomes, Content, etc.
        doc.add_heading('LEARNING OUTCOMES', level=2)
        for i in range(1, 5):
            doc.add_paragraph(f"CO{i}: {data.get(f'learning_outcome_{i}', '')}")
            
        sections = [
            ("INTRODUCTION", data.get('introduction')),
            ("DETAILS OF THE EVENT", data.get('details_of_the_event')),
            ("DESCRIPTION OF THE EVENT", data.get('description_of_the_event')),
            ("BENEFICIARIES", data.get('beneficiaries')),
            ("SESSION OVERVIEW", data.get('session_overview')),
            ("CONCLUSION", data.get('conclusion'))
        ]
        
        for title, content in sections:
            doc.add_heading(title, level=2)
            add_html_to_docx(content, doc)

    # Save to buffer
    f = io.BytesIO()
    doc.save(f)
    f.seek(0)

    # Clean filename
    safe_name = "".join(c for c in report_name if c.isalnum() or c in (' ', '-', '_')).strip()
    filename = f"{safe_name or 'Report'}.docx"

    return send_file(
        f,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    )

if __name__ == '__main__':
    app.run(debug=True)

