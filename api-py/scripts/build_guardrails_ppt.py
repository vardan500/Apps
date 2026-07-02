"""Generate a PowerPoint deck describing the 5-layer guardrail pipeline."""
from pathlib import Path
from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN

NAVY = RGBColor(0x0B, 0x2A, 0x4A)
TEAL = RGBColor(0x00, 0x8C, 0x9E)
LIGHT = RGBColor(0xF2, 0xF5, 0xF8)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
GREY = RGBColor(0x55, 0x60, 0x6E)
ACCENT = RGBColor(0xE2, 0x6A, 0x2C)
GREEN = RGBColor(0x2E, 0x8B, 0x57)
RED = RGBColor(0xB0, 0x2A, 0x37)

LAYERS = [
    {
        "n": 1,
        "title": "Regex PII Redaction",
        "component": "PiiRedactor  (services/pii_redactor.py)",
        "stage": "Pre-call  •  Prompt",
        "purpose": "Deterministic masking of structured PII before anything else touches the text.",
        "details": [
            "Masks SSN, account numbers, card numbers (Luhn-aware)",
            "Masks email, phone, context-anchored DOB",
            "Runs first so downstream ML doesn't miscategorize structured PII",
            "Always-on — no external dependency, cannot fail open",
        ],
        "color": TEAL,
    },
    {
        "n": 2,
        "title": "Azure AI Language PII (NER)",
        "component": "PiiScrubber  (services/language_pii.py)",
        "stage": "Pre-call  •  Prompt",
        "purpose": "ML/NER layer over regex-masked text for unstructured PII.",
        "details": [
            "Detects names, addresses, organizations, locations",
            "Operates on already regex-masked text",
            "Optional — falls back to regex-only if unconfigured",
            "Categories captured in audit log",
        ],
        "color": TEAL,
    },
    {
        "n": 3,
        "title": "Content Safety + Prompt Shields",
        "component": "ContentSafetyGuard  (services/content_safety.py)",
        "stage": "Pre-call  •  Prompt",
        "purpose": "Severity scoring and jailbreak detection on the inbound prompt.",
        "details": [
            "AnalyzeText: Hate / SelfHarm / Sexual / Violence  (0/2/4/6)",
            "Prompt Shields: jailbreak & indirect-injection detection",
            "Blocks if any category ≥ configured threshold",
            "Fail-closed: errors synthesize severity=6 to block",
        ],
        "color": ACCENT,
    },
    {
        "n": 4,
        "title": "Foundry Model Content Filter",
        "component": "FoundryChatService  (services/foundry_chat.py)",
        "stage": "In-call  •  Model boundary",
        "purpose": "Azure AI Foundry's built-in content filter on the deployment itself.",
        "details": [
            "AsyncAzureOpenAI call to allow-listed deployments only",
            "Foundry may reject with HTTP 400 + content_filter code",
            "Managed-identity auth in deployed envs (keys only for local dev)",
            "Model catalog (FOUNDRY_MODELS) is config, not code",
        ],
        "color": ACCENT,
    },
    {
        "n": 5,
        "title": "Content Safety on Response",
        "component": "ContentSafetyGuard.analyze (post-call)",
        "stage": "Post-call  •  Model output",
        "purpose": "Re-scan model output before returning it to the user.",
        "details": [
            "Same severity model as Layer 3 applied to the response",
            "Blocks unsafe completions even if model bypassed earlier checks",
            "Block source + categories recorded in audit log",
            "Two-sided enforcement: never trust the model to self-govern",
        ],
        "color": RED,
    },
]


def add_bg(slide, color):
    bg = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(13.333), Inches(7.5))
    bg.fill.solid(); bg.fill.fore_color.rgb = color
    bg.line.fill.background()
    bg.shadow.inherit = False
    return bg


def add_text(slide, x, y, w, h, text, size=18, bold=False, color=NAVY, align=PP_ALIGN.LEFT, font="Calibri"):
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = Inches(0.05)
    p = tf.paragraphs[0]
    p.alignment = align
    r = p.add_run()
    r.text = text
    r.font.name = font
    r.font.size = Pt(size)
    r.font.bold = bold
    r.font.color.rgb = color
    return tb


def add_bullets(slide, x, y, w, h, items, size=16, color=NAVY):
    tb = slide.shapes.add_textbox(x, y, w, h)
    tf = tb.text_frame
    tf.word_wrap = True
    for i, item in enumerate(items):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = PP_ALIGN.LEFT
        p.space_after = Pt(6)
        r = p.add_run()
        r.text = f"•  {item}"
        r.font.name = "Calibri"
        r.font.size = Pt(size)
        r.font.color.rgb = color
    return tb


def title_slide(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    add_bg(s, NAVY)
    # accent bar
    bar = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.6), Inches(2.6), Inches(0.15), Inches(2.6))
    bar.fill.solid(); bar.fill.fore_color.rgb = TEAL; bar.line.fill.background()

    add_text(s, Inches(0.9), Inches(2.4), Inches(11.5), Inches(1.2),
             "5-Layer Guardrail Pipeline", size=44, bold=True, color=WHITE)
    add_text(s, Inches(0.9), Inches(3.4), Inches(11.5), Inches(0.8),
             "Credit Union AI Chat  •  Defense-in-Depth for NCUA-Examinable AI",
             size=22, color=RGBColor(0xCF, 0xE2, 0xEA))
    add_text(s, Inches(0.9), Inches(4.4), Inches(11.5), Inches(0.6),
             "Two-sided enforcement  ·  Fail-closed  ·  Examiner-reviewable audit trail",
             size=16, color=RGBColor(0x9E, 0xB6, 0xC6))
    add_text(s, Inches(0.9), Inches(6.6), Inches(11.5), Inches(0.4),
             "apps/api-py  ·  FastAPI + Azure AI Foundry + Content Safety + Language",
             size=12, color=RGBColor(0x7A, 0x90, 0xA0))


def overview_slide(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    add_bg(s, WHITE)
    # header bar
    hdr = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(13.333), Inches(0.9))
    hdr.fill.solid(); hdr.fill.fore_color.rgb = NAVY; hdr.line.fill.background()
    add_text(s, Inches(0.5), Inches(0.2), Inches(12), Inches(0.6),
             "Pipeline Overview — every chat turn flows through 5 checks",
             size=24, bold=True, color=WHITE)

    # 5 boxes across
    box_w = Inches(2.35); box_h = Inches(3.2); gap = Inches(0.15)
    start_x = Inches(0.45); y = Inches(1.5)
    for i, layer in enumerate(LAYERS):
        x = start_x + (box_w + gap) * i
        box = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, box_w, box_h)
        box.fill.solid(); box.fill.fore_color.rgb = LIGHT
        box.line.color.rgb = layer["color"]; box.line.width = Pt(2)

        # number circle
        num = s.shapes.add_shape(MSO_SHAPE.OVAL, x + Inches(0.85), y - Inches(0.3), Inches(0.65), Inches(0.65))
        num.fill.solid(); num.fill.fore_color.rgb = layer["color"]; num.line.fill.background()
        ntf = num.text_frame; ntf.margin_top = Inches(0.02)
        np = ntf.paragraphs[0]; np.alignment = PP_ALIGN.CENTER
        nr = np.add_run(); nr.text = str(layer["n"])
        nr.font.size = Pt(22); nr.font.bold = True; nr.font.color.rgb = WHITE

        add_text(s, x + Inches(0.1), y + Inches(0.55), box_w - Inches(0.2), Inches(0.9),
                 layer["title"], size=14, bold=True, color=NAVY, align=PP_ALIGN.CENTER)
        add_text(s, x + Inches(0.1), y + Inches(1.55), box_w - Inches(0.2), Inches(0.4),
                 layer["stage"], size=10, bold=True, color=layer["color"], align=PP_ALIGN.CENTER)
        add_text(s, x + Inches(0.15), y + Inches(2.0), box_w - Inches(0.3), Inches(1.1),
                 layer["purpose"], size=10, color=GREY, align=PP_ALIGN.CENTER)

        if i < len(LAYERS) - 1:
            arr = s.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW,
                                     x + box_w + Inches(0.005), y + Inches(1.4),
                                     Inches(0.14), Inches(0.4))
            arr.fill.solid(); arr.fill.fore_color.rgb = NAVY; arr.line.fill.background()

    # flow legend
    add_text(s, Inches(0.5), Inches(5.1), Inches(12.3), Inches(0.4),
             "Request  →  Pre-call redaction & screening  →  Model  →  Post-call screening  →  Response",
             size=14, bold=True, color=NAVY, align=PP_ALIGN.CENTER)

    # principles footer
    foot = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, Inches(5.9), Inches(13.333), Inches(1.6))
    foot.fill.solid(); foot.fill.fore_color.rgb = LIGHT; foot.line.fill.background()
    add_text(s, Inches(0.5), Inches(6.0), Inches(12.3), Inches(0.4),
             "Design Principles", size=14, bold=True, color=NAVY)
    add_bullets(s, Inches(0.5), Inches(6.4), Inches(12.3), Inches(1.0), [
        "Two-sided enforcement: app-layer redaction PLUS Content Safety on both prompt and response",
        "Fail-closed: any guardrail error blocks the turn — Content Safety errors synthesize severity=6",
        "Every turn audited: model, block source, redacted categories, jailbreak flag, token counts → Log Analytics (7-yr retention)",
    ], size=12)


def layer_slide(prs, layer):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    add_bg(s, WHITE)

    # left color band
    band = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(3.2), Inches(7.5))
    band.fill.solid(); band.fill.fore_color.rgb = layer["color"]; band.line.fill.background()

    # big number
    num = s.shapes.add_shape(MSO_SHAPE.OVAL, Inches(0.85), Inches(0.9), Inches(1.5), Inches(1.5))
    num.fill.solid(); num.fill.fore_color.rgb = WHITE; num.line.fill.background()
    ntf = num.text_frame; ntf.margin_top = Inches(0.05)
    np = ntf.paragraphs[0]; np.alignment = PP_ALIGN.CENTER
    nr = np.add_run(); nr.text = str(layer["n"])
    nr.font.size = Pt(60); nr.font.bold = True; nr.font.color.rgb = layer["color"]

    add_text(s, Inches(0.3), Inches(2.6), Inches(2.6), Inches(0.4),
             "LAYER", size=14, bold=True, color=WHITE, align=PP_ALIGN.CENTER)
    add_text(s, Inches(0.3), Inches(3.1), Inches(2.6), Inches(0.4),
             layer["stage"], size=12, bold=True,
             color=RGBColor(0xFF, 0xFF, 0xFF), align=PP_ALIGN.CENTER)

    # right side content
    add_text(s, Inches(3.6), Inches(0.6), Inches(9.4), Inches(0.9),
             layer["title"], size=32, bold=True, color=NAVY)
    add_text(s, Inches(3.6), Inches(1.5), Inches(9.4), Inches(0.4),
             layer["component"], size=14, bold=True, color=layer["color"], font="Consolas")
    add_text(s, Inches(3.6), Inches(2.05), Inches(9.4), Inches(0.4),
             "Purpose", size=13, bold=True, color=GREY)
    add_text(s, Inches(3.6), Inches(2.45), Inches(9.4), Inches(0.9),
             layer["purpose"], size=17, color=NAVY)
    add_text(s, Inches(3.6), Inches(3.6), Inches(9.4), Inches(0.4),
             "Key behaviors", size=13, bold=True, color=GREY)
    add_bullets(s, Inches(3.6), Inches(4.05), Inches(9.4), Inches(3.2),
                layer["details"], size=15, color=NAVY)


def summary_slide(prs):
    s = prs.slides.add_slide(prs.slide_layouts[6])
    add_bg(s, WHITE)
    hdr = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(13.333), Inches(0.9))
    hdr.fill.solid(); hdr.fill.fore_color.rgb = NAVY; hdr.line.fill.background()
    add_text(s, Inches(0.5), Inches(0.2), Inches(12), Inches(0.6),
             "Why this matters — NCUA examiner posture", size=24, bold=True, color=WHITE)

    cards = [
        ("Defense in depth", "Five independent checks. No single layer is the choke point — a regex miss is caught by Language, a Language miss by Content Safety, a Content Safety miss by Foundry's model filter.", GREEN),
        ("Two-sided enforcement", "Content Safety screens both the inbound prompt AND the outbound response. The model is never trusted to self-govern.", TEAL),
        ("Fail closed", "If any guardrail service errors, the turn is blocked — Content Safety failures synthesize severity=6.", ACCENT),
        ("Examiner-ready audit", "Every turn logs model, block source, redacted categories, jailbreak flag, token counts → Log Analytics (7-year retention).", NAVY),
    ]
    card_w = Inches(6.1); card_h = Inches(2.7); gap = Inches(0.25)
    positions = [
        (Inches(0.4), Inches(1.2)),
        (Inches(0.4) + card_w + gap, Inches(1.2)),
        (Inches(0.4), Inches(1.2) + card_h + gap),
        (Inches(0.4) + card_w + gap, Inches(1.2) + card_h + gap),
    ]
    for (title, body, color), (x, y) in zip(cards, positions):
        box = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, card_w, card_h)
        box.fill.solid(); box.fill.fore_color.rgb = LIGHT
        box.line.color.rgb = color; box.line.width = Pt(2.25)
        add_text(s, x + Inches(0.3), y + Inches(0.2), card_w - Inches(0.6), Inches(0.6),
                 title, size=20, bold=True, color=color)
        add_text(s, x + Inches(0.3), y + Inches(0.95), card_w - Inches(0.6), card_h - Inches(1.1),
                 body, size=14, color=NAVY)

    add_text(s, Inches(0.5), Inches(7.0), Inches(12.3), Inches(0.4),
             "Production target: VNet-integrated App Service · PaaS via private endpoints · Managed identities · No public model endpoints",
             size=11, color=GREY, align=PP_ALIGN.CENTER)


def main():
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    title_slide(prs)
    overview_slide(prs)
    for layer in LAYERS:
        layer_slide(prs, layer)
    summary_slide(prs)

    out = Path(__file__).resolve().parents[1] / "docs" / "guardrails-5-layer.pptx"
    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(out)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
