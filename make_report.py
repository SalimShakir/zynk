#!/usr/bin/env python3
"""
Zynk Receiver - Project Audit & Share Brochure
Generates: Zynk_Audit_Report.pdf
"""
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch, mm
from reportlab.lib.colors import HexColor, white
from reportlab.lib.enums import TA_LEFT, TA_CENTER
from reportlab.platypus import (
    BaseDocTemplate, PageTemplate, Frame, Paragraph, Spacer, Table,
    TableStyle, Image, PageBreak, KeepTogether, HRFlowable,
)
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib import colors

# ------------------------------------------------------------------ palette
NAVY      = HexColor("#07090d")
PANEL     = HexColor("#11151c")
PANEL2    = HexColor("#161d29")
STROKE    = HexColor("#2a3340")
ACCENT    = HexColor("#34d399")
ACCENT_DK = HexColor("#0b7c55")
TEXT      = HexColor("#f3f5f9")
MUTED     = HexColor("#8a93a6")
DANGER    = HexColor("#fb7185")
WARN      = HexColor("#fbbf24")
GREEN     = HexColor("#22c55e")

styles = getSampleStyleSheet()

cover_title = ParagraphStyle("coverTitle", parent=styles["Normal"],
    fontName="Helvetica-Bold", fontSize=34, leading=40, textColor=white,
    alignment=TA_CENTER, spaceAfter=10)
cover_sub   = ParagraphStyle("coverSub", parent=styles["Normal"],
    fontName="Helvetica", fontSize=16, leading=22, textColor=MUTED,
    alignment=TA_CENTER, spaceAfter=26)
h1 = ParagraphStyle("h1", parent=styles["Normal"],
    fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=TEXT,
    spaceBefore=6, spaceAfter=8)
h2 = ParagraphStyle("h2", parent=styles["Normal"],
    fontName="Helvetica-Bold", fontSize=13, leading=17, textColor=ACCENT,
    spaceBefore=12, spaceAfter=5)
body = ParagraphStyle("body", parent=styles["Normal"],
    fontName="Helvetica", fontSize=9.5, leading=14, textColor=TEXT,
    alignment=TA_LEFT, spaceAfter=5)
body_sm = ParagraphStyle("bodySm", parent=body, fontSize=8.5, leading=12,
                         textColor=MUTED)
code = ParagraphStyle("code", parent=styles["Normal"],
    fontName="Courier-Bold", fontSize=8.6, leading=12,
    textColor=ACCENT, backColor=PANEL2, borderPadding=6,
    borderWidth=0.5, borderColor=STROKE, spaceBefore=3, spaceAfter=6)
bullet = ParagraphStyle("bullet", parent=body, leftIndent=12, bulletIndent=2,
                        spaceAfter=2.5, leading=13)
cell_h = ParagraphStyle("cellH", parent=styles["Normal"],
    fontName="Helvetica-Bold", fontSize=8.6, leading=11, textColor=white)
cell   = ParagraphStyle("cell", parent=styles["Normal"],
    fontName="Helvetica", fontSize=8.4, leading=11, textColor=TEXT)
cell_sm = ParagraphStyle("cellSm", parent=cell, fontSize=7.8, leading=10)

def P(text, style=body): return Paragraph(text, style)

def panel(title, items, accent=ACCENT):
    """A colored panel block with a title and list of (label, text) items."""
    rows = [[Paragraph(f"<b>{title}</b>", ParagraphStyle(
        "pt", fontName="Helvetica-Bold", fontSize=11, leading=14,
        textColor=accent, spaceAfter=5))]]
    inner = []
    for label, txt in items:
        inner.append(Paragraph(
            f'<font color="#cbd5e1"><b>{label}</b></font>  {txt}', cell))
    rows.append([inner])
    t = Table(rows, colWidths=[7.0*inch])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (0,0), PANEL),
        ("BACKGROUND", (0,1), (0,1), PANEL2),
        ("BOX", (0,0), (-1,-1), 0.75, accent),
        ("LINEBELOW", (0,0), (0,0), 0.75, accent),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 10),
        ("RIGHTPADDING", (0,0), (-1,-1), 10),
        ("TOPPADDING", (0,0), (-1,0), 6),
        ("BOTTOMPADDING", (0,0), (-1,0), 6),
        ("TOPPADDING", (0,1), (-1,1), 7),
        ("BOTTOMPADDING", (0,1), (-1,1), 7),
    ]))
    return [Spacer(1, 4), t, Spacer(1, 8)]

def two_col(left_rows, right_rows):
    lw = 3.4*inch; rw = 3.4*inch
    data = [[left_rows, right_rows]]
    t = Table(data, colWidths=[lw, rw])
    t.setStyle(TableStyle([
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 4),
        ("RIGHTPADDING", (0,0), (-1,-1), 4),
        ("TOPPADDING", (0,0), (-1,-1), 2),
        ("BOTTOMPADDING", (0,0), (-1,-1), 2),
    ]))
    return t

story = []

# ===================================================================== COVER
story.append(Spacer(1, 0.5*inch))
logo_row = Table([[Paragraph("Zynk", ParagraphStyle(
    "logo", fontName="Helvetica-Bold", fontSize=40, leading=44,
    textColor=ACCENT, alignment=TA_CENTER))]], colWidths=[7.0*inch])
story.append(logo_row)
story.append(Spacer(1, 8))
story.append(P("PC Receiver &amp; Mobile Controller", ParagraphStyle(
    "csub", parent=cover_sub, fontSize=15, textColor=MUTED)))
story.append(Spacer(1, 14))
story.append(HRFlowable(width="40%", thickness=1.2, color=ACCENT,
                        hAlign="CENTER"))
story.append(Spacer(1, 16))
story.append(P("Project Audit &amp; Share Guide", ParagraphStyle(
    "ct2", parent=cover_sub, fontSize=13, textColor=TEXT)))
story.append(Spacer(1, 22))

cover_meta = Table([
    [P("WHAT", cell_h), P("iPhone / Android-as-controller for your PC<br/>gamepad, gyro, trackpad &amp; driving", cell)],
    [P("PLATFORM", cell_h), P("Windows PC receiver (Python + aiohttp)<br/>phone connects via local Wi-Fi", cell)],
    [P("FILE TO SHARE", cell_h), P("dist/Zynk-Receiver.zip<br/>(your friend unzips → runs install.bat)", cell)],
    [P("STATUS", cell_h), P('<font color="#22c55e"><b>Ship-ready to a friend</b></font>', cell)],
], colWidths=[1.1*inch, 5.9*inch])
cover_meta.setStyle(TableStyle([
    ("BACKGROUND", (0,0), (-1,-1), PANEL2),
    ("BOX", (0,0), (-1,-1), 0.75, STROKE),
    ("INNERGRID", (0,0), (-1,-1), 0.4, PANEL),
    ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
    ("LEFTPADDING", (0,0), (-1,-1), 10),
    ("RIGHTPADDING", (0,0), (-1,-1), 10),
    ("TOPPADDING", (0,0), (-1,-1), 7),
    ("BOTTOMPADDING", (0,0), (-1,-1), 7),
]))
story.append(cover_meta)
story.append(Spacer(1, 20))
story.append(P("Single-user, LAN-only controller. PIN-paired. One phone at a time.<br/>"
               "Source ships to the phone (browser); server logic can be hidden via .exe build.",
    ParagraphStyle("cnote", parent=body_sm, alignment=TA_CENTER, textColor=MUTED)))
story.append(PageBreak())

# ===================================================================== 1. WHAT IT IS
story.append(P("1&nbsp;·&nbsp;What Zynk Is", h1))
story.append(P("Zynk turns your Windows PC into a receiver that your phone controls over "
    "your local Wi-Fi. The phone runs a full-screen web app (PWA) and the PC injects "
    "keyboard, mouse, virtual-Xbox-gamepad, pen/stylus and scroll input into your games "
    "(e.g. Minecraft) using Win32 APIs and the ViGEmBus virtual controller driver."))
story.append(Spacer(1, 4))
story.append(P("There is <b>no app to install on the phone</b> — just open the PC's URL "
    "in Safari/Chrome and tap <i>Add to Home Screen</i>.", body_sm))
story.append(PageBreak())

# ===================================================================== 2. FEATURES AUDIT
story.append(P("2&nbsp;·&nbsp;Features Audit", h1))

story.append(P("Core input paths", h2))
story.extend(panel("Game / Pad / Desk modes", [
    ("Game", "On-screen buttons mapped to gamepad keys/buttons + keyboard keys."),
    ("Pad",  "Full-screen trackpad + left/right-click + scroll."),
    ("Desk", "Canvas/stylus surface with pressure + tilt (Windows Ink where available)."),
]))
story.extend(panel("Drive mode", [
    ("Tilt steer", "Phone tilt drives the left joystick (steer)."),
    ("Throttle/brake", "On-screen slide controls map to right/left triggers."),
    ("Ctr button", "Hold-to-pause + release-to-recenter tilt (GYRO_RECENTER)."),
]))
story.extend(panel("Gyro aim (Game mode)", [
    ("Mapping", "Classic (orientation-independent) or Auto (gravity + screen-angle)."),
    ("Recenter", "GYRO_RECENTER re-zeroes tilt on release."),
]))

story.append(Spacer(1, 4))
story.append(P("New in this build", h2))
story.extend(panel("Latest additions", [
    ("PIN persistence", "Last PIN remembered in session storage — survives reload / zoom-reset."),
    ("Scan QR to pair", "Phone camera scans the PC's QR code for one-tap pairing (jsQR + BarcodeDetector)."),
    ("Reset view button", "Floating button appears on accidental pinch-zoom; tap to restore 1× (with reload fallback)."),
    ("Export / Import", "Save &amp; move layouts + settings between phones (Settings → System → Backup)."),
]))

story.append(Spacer(1, 4))
story.append(P("Safety &amp; pairing", h2))
story.extend(panel("Pairing &amp; disconnect safety", [
    ("PIN gate", "6-digit random PIN regenerated every server start; rejected before the WebSocket opens (HTTP 403)."),
    ("Disconnect = release", "finally: release_everything() clears held keys, mouse buttons, pen contact, and resets the virtual gamepad — no stuck 'walking into lava' on Wi-Fi blip."),
    ("One device only", "A single virtual Xbox controller — connecting a second phone fights the first. Disconnect phone A before pairing phone B."),
]))

# ===================================================================== 3. FILE INVENTORY
story.append(PageBreak())
story.append(P("3&nbsp;·&nbsp;File Inventory", h1))

files = [
    ("zynk_server.py", "WebSocket receiver + input injection + SSL cert + QR generation"),
    ("index.html",  "Phone PWA UI + all control logic (≈137 KB)"),
    ("jsqr.min.js", "QR-code decoder library (fallback when BarcodeDetector is unavailable)"),
    ("manifest.json","PWA manifest (standalone, 192/512/maskable icons)"),
    ("install.bat", "One-time setup: Python → deps → ViGEmBus driver → firewall → run"),
    ("start.bat",   "Daily launcher: just runs zynk_server.py"),
    ("requirements.txt","aiohttp, vgamepad, cryptography, qrcode[pil]"),
    ("README.txt",  "Friend-facing quick setup steps"),
    ("make_share.bat","Builds dist/Zynk-Receiver.zip (excludes secrets)"),
    ("icons/",      "PWA icons (180/192/512/maskable-512)"),
    ("dist/Zynk-Receiver.zip","The share-ready package"),
]
rows = [[Paragraph("File", cell_h), Paragraph("Purpose", cell_h)]]
for name, desc in files:
    rows.append([Paragraph(f"<font color='#86efac'><b>{name}</b></font>", cell),
                 Paragraph(desc, cell)])
ft = Table(rows, colWidths=[1.9*inch, 5.1*inch], repeatRows=1)
ft.setStyle(TableStyle([
    ("BACKGROUND", (0,0), (-1,0), NAVY),
    ("ROWBACKGROUNDS", (0,1), (-1,-1), [PANEL, PANEL2]),
    ("BOX", (0,0), (-1,-1), 0.75, STROKE),
    ("INNERGRID", (0,0), (-1,-1), 0.4, PANEL),
    ("VALIGN", (0,0), (-1,-1), "TOP"),
    ("LEFTPADDING", (0,0), (-1,-1), 8),
    ("RIGHTPADDING", (0,0), (-1,-1), 8),
    ("TOPPADDING", (0,0), (-1,-1), 5),
    ("BOTTOMPADDING", (0,0), (-1,-1), 5),
]))
story.append(ft)
story.append(Spacer(1, 8))
story.append(P("<b>Do NOT share:</b> cert.pem, key.pem (private key), qr.png, __pycache__/ — "
    "these auto-generate on first run and are excluded from the share ZIP.", body_sm))

# ===================================================================== 4. HOW TO SHARE
story.append(PageBreak())
story.append(P("4&nbsp;·&nbsp;How to Share With a Friend", h1))
story.append(P("Give them <b>one file</b>:", h2))
share_file = Table([[Paragraph("dist/Zynk-Receiver.zip", code)]],
    colWidths=[7.0*inch])
share_file.setStyle(TableStyle([
    ("BACKGROUND", (0,0), (-1,-1), PANEL2),
    ("BOX", (0,0), (-1,-1), 1, ACCENT),
    ("LEFTPADDING", (0,0), (-1,-1), 12), ("RIGHTPADDING", (0,0), (-1,-1), 12),
    ("TOPPADDING", (0,0), (-1,-1), 10), ("BOTTOMPADDING", (0,0), (-1,-1), 10),
    ("ALIGN", (0,0), (-1,-1), "CENTER"),
]))
story.append(share_file)
story.append(Spacer(1, 10))

steps = [
    ("1", "Unzip the folder anywhere on the PC."),
    ("2", "Double-click <b>install.bat</b> → click <b>Yes</b> on the admin prompt."),
    ("3", "Wait: it installs Python (if missing), the ViGEmBus controller driver, "
          "the Python dependencies, and a Windows Firewall rule — automatically."),
    ("4", "The console prints a URL like <b>https://192.168.1.50:8000</b> and a "
          "<b>6-digit PIN</b>."),
    ("5", "Phone on the same Wi-Fi opens the URL, taps through the self-signed-cert "
          "warning, enters the PIN, taps <b>Start</b>."),
]
step_rows = []
for n, s in steps:
    step_rows.append([Paragraph(n, ParagraphStyle(
        "sn", fontName="Helvetica-Bold", fontSize=12, textColor=ACCENT, alignment=TA_CENTER)),
        Paragraph(s, cell)])
st = Table(step_rows, colWidths=[0.45*inch, 6.55*inch])
st.setStyle(TableStyle([
    ("BOX", (0,0), (-1,-1), 0.75, STROKE),
    ("INNERGRID", (0,0), (-1,-1), 0.4, PANEL),
    ("ROWBACKGROUNDS", (0,0), (-1,-1), [PANEL, PANEL2]),
    ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
    ("LEFTPADDING", (0,0), (-1,-1), 8),
    ("TOPPADDING", (0,0), (-1,-1), 6),
    ("BOTTOMPADDING", (0,0), (-1,-1), 6),
]))
story.append(st)
story.append(Spacer(1, 8))
story.append(P("Daily use after that: double-click <b>start.bat</b>. The PIN changes on "
    "every start, so use the current one shown in the console.", body_sm))

# ===================================================================== 5. SECURITY AUDIT
story.append(PageBreak())
story.append(P("5&nbsp;·&nbsp;Security Audit (Threat Model: Trusted Home LAN)", h1))
sec_rows = [
    ("PIN rejected before WebSocket upgrade", "Done — ws_handler returns HTTP 403 before ws.prepare().", "PASS"),
    ("Rate-limit on bad PINs", "Not implemented. 6-digit random PIN on trusted LAN is acceptable; defer.", "INFO"),
    ("Release all inputs on disconnect", "Done — finally: release_everything() covers keys, mouse, pen, gamepad.", "PASS"),
    ("Message size cap", "Not set (aiohttp default 4 MB). Unknown message types are no-ops inside try/except.", "INFO"),
    ("Self-signed TLS cert", "Auto-generated per machine; phone shows 'Not secure' → Advanced → Proceed. Acceptable for LAN.", "INFO"),
    ("Private key leaked in share", "Avoided — cert.pem/key.pem/qr.png/__pycache__ excluded from share ZIP.", "PASS"),
    ("Client source visible", "Unavoidable — the browser must execute index.html. Obfuscation only, not hiding.", "INFO"),
    ("Server source visible", "Ships as .py in the ZIP. Use Nuitka/PyInstaller onefile .exe if you want to hide server logic.", "INFO"),
]
rows = [[Paragraph("Item", cell_h), Paragraph("Status / Notes", cell_h), Paragraph("Verdict", cell_h)]]
sec_rows_list = list(sec_rows)
for item, note, verdict in sec_rows_list:
    vcolor = GREEN if verdict=="PASS" else WARN
    vhex = vcolor.hexval()
    rows.append([Paragraph(item, cell), Paragraph(note, cell_sm),
                 Paragraph(f"<font color='#{vhex}'><b>{verdict}</b></font>", cell)])
st = Table(rows, colWidths=[2.3*inch, 3.7*inch, 1.0*inch], repeatRows=1)
st.setStyle(TableStyle([
    ("BACKGROUND", (0,0), (-1,0), NAVY),
    ("ROWBACKGROUNDS", (0,1), (-1,-1), [PANEL, PANEL2]),
    ("BOX", (0,0), (-1,-1), 0.75, STROKE),
    ("INNERGRID", (0,0), (-1,-1), 0.4, PANEL),
    ("VALIGN", (0,0), (-1,-1), "TOP"),
    ("LEFTPADDING", (0,0), (-1,-1), 8), ("RIGHTPADDING", (0,0), (-1,-1), 8),
    ("TOPPADDING", (0,0), (-1,-1), 5), ("BOTTOMPADDING", (0,0), (-1,-1), 5),
]))
story.append(st)

# ===================================================================== 6. KNOWN LIMITS
story.append(Spacer(1, 10))
story.append(P("Known limitations &amp; gotchas", h2))
lims = [
    "Windows only — input layer is Win32 + ViGEmBus (virtual Xbox controller).",
    "ViGEmBus driver must be installed (install.bat handles this automatically).",
    "PIN regenerates on every server start — always read the current PIN.",
    "One phone at a time — two phones fight the same virtual gamepad.",
    "Self-signed cert — first load shows a browser warning (dismiss once).",
    "Guest Wi-Fi / AP isolation blocks phone↔PC — use the main home network.",
    "Phone layouts/settings are per-device localStorage — use Export/Import to move them.",
    "Real gyro/tilt only validates on a real iPhone/Android; desktop cannot feed true motion.",
]
for l in lims:
    story.append(P("•  " + l, bullet))

# ===================================================================== 7. QUICK REFERENCE
story.append(PageBreak())
story.append(P("6&nbsp;·&nbsp;Quick Reference Card", h1))
qr_card = Table([
    [P("File to send", cell_h), P("dist/Zynk-Receiver.zip", cell)],
    [P("Friend runs", cell_h), P("install.bat (click Yes on admin prompt)", cell)],
    [P("Daily launcher", cell_h), P("start.bat", cell)],
    [P("Phone URL", cell_h), P("https://<pc-ip>:8000 (from console)", cell)],
    [P("Pairing", cell_h), P("6-digit PIN, or Scan PC QR code", cell)],
    [P("Stuck input / Wi-Fi blip", cell_h), P("Auto-released on disconnect", cell)],
    [P("Accidental zoom", cell_h), P("Tap the 'Reset view' button that appears", cell)],
    [P("Move settings to another phone", cell_h), P("Settings → System → Export / Import", cell)],
], colWidths=[1.9*inch, 5.1*inch])
qr_card.setStyle(TableStyle([
    ("BACKGROUND", (0,0), (0,-1), PANEL),
    ("BACKGROUND", (1,0), (1,-1), PANEL2),
    ("BOX", (0,0), (-1,-1), 0.75, ACCENT),
    ("INNERGRID", (0,0), (-1,-1), 0.4, PANEL),
    ("VALIGN", (0,0), (-1,-1), "TOP"),
    ("LEFTPADDING", (0,0), (-1,-1), 8), ("RIGHTPADDING", (0,0), (-1,-1), 8),
    ("TOPPADDING", (0,0), (-1,-1), 5), ("BOTTOMPADDING", (0,0), (-1,-1), 5),
]))
story.append(qr_card)
story.append(Spacer(1, 14))
story.append(HRFlowable(width="100%", thickness=0.6, color=STROKE))
story.append(Spacer(1, 6))
story.append(P("Zynk Receiver · Local-Wi-Fi gamepad/gyro controller · "
               "generated for sharing with a friend", ParagraphStyle(
    "foot", parent=body_sm, alignment=TA_CENTER, textColor=MUTED)))

# ------------------------------------------------------------------ page furniture
def on_page(canvas, doc):
    canvas.saveState()
    canvas.setFillColor(NAVY)
    canvas.rect(0, 0, letter[0], 0.55*inch, stroke=0, fill=1)
    canvas.setFillColor(ACCENT)
    canvas.rect(0, 0.55*inch, letter[0], 0.035*inch, stroke=0, fill=1)
    canvas.setFillColor(MUTED)
    canvas.setFont("Helvetica", 7.5)
    canvas.drawString(0.75*inch, 0.3*inch, "Zynk Receiver — Project Audit & Share Guide")
    canvas.drawRightString(letter[0]-0.75*inch, 0.3*inch, "Page %d" % doc.page)
    canvas.restoreState()

doc = BaseDocTemplate("Zynk_Audit_Report.pdf", pagesize=letter,
    leftMargin=0.75*inch, rightMargin=0.75*inch,
    topMargin=0.7*inch, bottomMargin=0.85*inch,
    title="Zynk Receiver — Project Audit & Share Guide",
    author="Zynk")
frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="f")
doc.addPageTemplates([PageTemplate(id="p", frames=[frame], onPage=on_page)])
doc.build(story)
print("PDF written: Zynk_Audit_Report.pdf")
