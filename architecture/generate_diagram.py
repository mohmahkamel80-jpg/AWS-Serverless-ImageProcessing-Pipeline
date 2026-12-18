#!/usr/bin/env python3
"""Generate the architecture diagram from one spec.

Outputs (next to this script):
  architecture.drawio  - editable in https://app.diagrams.net (AWS icons)
  architecture.svg     - vector version
  architecture.png     - embedded in the README (needs `rsvg-convert`, optional)

Usage: python3 architecture/generate_diagram.py
"""
import html
import os
import shutil
import subprocess

OUT = os.path.dirname(os.path.abspath(__file__))
W, H = 1570, 960
CARD_W, CARD_H = 156, 58

# AWS category colours
COMPUTE, STORAGE, INTEGRATION, DATABASE, NETWORK, GENERIC = "#ED7100", "#7AA116", "#E7157B", "#C925D1", "#8C4FFF", "#232F3E"

# id: (center x, center y, name, subtitle, colour, glyph, draw.io icon, width)
NODES = {
    "client":     (80, 195, "Client", "browser / app", GENERIC, "App", "mxgraph.aws4.client", 130),
    "apigw":      (262, 195, "API Gateway", "HTTP API", NETWORK, "API", "mxgraph.aws4.api_gateway", CARD_W),
    "presign":    (480, 140, "Lambda", "presign URL", COMPUTE, "\u03bb", "mxgraph.aws4.lambda", CARD_W),
    "status":     (480, 250, "Lambda", "status lookup", COMPUTE, "\u03bb", "mxgraph.aws4.lambda", CARD_W),
    "ddb":        (916, 195, "DynamoDB", "image metadata", DATABASE, "DDB", "mxgraph.aws4.dynamodb", CARD_W),
    "s3src":      (262, 560, "S3", "source bucket", STORAGE, "S3", "mxgraph.aws4.s3", CARD_W),
    "sqs":        (480, 560, "SQS", "ingest queue", INTEGRATION, "SQS", "mxgraph.aws4.sqs", CARD_W),
    "dispatcher": (698, 560, "Lambda", "dispatcher", COMPUTE, "\u03bb", "mxgraph.aws4.lambda", CARD_W),
    "sfn":        (916, 560, "Step Functions", "Standard workflow", INTEGRATION, "SF", "mxgraph.aws4.step_functions", CARD_W),
    "s3dest":     (1440, 560, "S3", "processed bucket", STORAGE, "S3", "mxgraph.aws4.s3", CARD_W),
    "cf":         (1440, 250, "CloudFront", "global CDN", NETWORK, "CF", "mxgraph.aws4.cloudfront", CARD_W),
    "viewers":    (1440, 30, "Viewers", "worldwide", GENERIC, "Web", "mxgraph.aws4.users", 120),
    "dlq":        (480, 800, "SQS", "dead-letter queue", INTEGRATION, "DLQ", "mxgraph.aws4.sqs", CARD_W),
    "alarm":      (698, 800, "CloudWatch", "DLQ alarm", INTEGRATION, "CW", "mxgraph.aws4.cloudwatch_2", CARD_W),
    "sns":        (916, 800, "SNS", "job events topic", INTEGRATION, "SNS", "mxgraph.aws4.sns", CARD_W),
    "subs":       (1164, 800, "Subscribers", "email / HTTPS / SQS", GENERIC, "@", "mxgraph.aws4.users", CARD_W),
}

# The Lambda workers are drawn as a container holding four functions
WORKERS = dict(x=1054, y=400, w=220, h=320)
WORKER_FUNCS = [  # name, sub, centre offset within container
    ("Validate", "ValidationError", 62, 78),
    ("Resize", "thumb + full", 158, 78),
    ("Watermark", "Pillow text", 62, 170),
    ("Metadata", "EXIF -> DynamoDB", 158, 170),
]

GROUPS = [  # id, label, x, y, w, h, style
    ("cloud", "AWS Cloud", 160, 64, 1385, 881, "cloud"),
    ("g_api", "Upload API", 172, 98, 410, 207, "zone"),
    ("g_ingest", "Event-driven ingestion", 172, 460, 630, 425, "zone"),
    ("g_orch", "Workflow", 818, 372, 482, 513, "zone"),
    ("g_cdn", "Delivery", 1330, 110, 200, 530, "zone"),
]


def card_box(nid):
    cx, cy, *_rest, width = NODES[nid]
    return cx - width / 2, cy - CARD_H / 2, width, CARD_H


def container_box(nid):
    if nid == "workers":
        return WORKERS["x"], WORKERS["y"], WORKERS["w"], WORKERS["h"]
    return card_box(nid)


def anchor(nid, side):
    x, y, w, h = container_box(nid)
    return {"l": (x, y + h / 2), "r": (x + w, y + h / 2), "t": (x + w / 2, y), "b": (x + w / 2, y + h)}[side]


SIDE_FRAC = {"l": (0, 0.5), "r": (1, 0.5), "t": (0.5, 0), "b": (0.5, 1)}

# src, src side, dst, dst side, waypoints, badge number (or None), badge position, style
EDGES = [
    ("client", "r", "apigw", "l", [], 1, (165, 195), "main"),
    ("apigw", "r", "presign", "l", [(371, 195), (371, 140)], 2, (371, 168), "main"),
    ("apigw", "r", "status", "l", [(371, 195), (371, 250)], None, None, "main"),
    ("client", "b", "s3src", "l", [(80, 560)], 3, (132, 560), "main"),
    ("s3src", "r", "sqs", "l", [], 4, (371, 560), "main"),
    ("sqs", "r", "dispatcher", "l", [], 5, (589, 560), "main"),
    ("dispatcher", "r", "sfn", "l", [], 6, (807, 560), "main"),
    ("sfn", "r", "workers", "l", [], 7, (1024, 560), "main"),
    ("workers", "r", "s3dest", "l", [], 8, (1316, 560), "main"),
    ("s3dest", "t", "cf", "b", [], 9, (1440, 405), "main"),
    ("cf", "t", "viewers", "b", [], 10, (1440, 150), "main"),
    ("presign", "r", "ddb", "l", [(700, 140), (700, 195)], None, None, "side"),
    ("status", "r", "ddb", "l", [(700, 250), (700, 195)], None, None, "side"),
    ("sfn", "t", "ddb", "b", [], None, None, "side"),
    ("workers", "t", "ddb", "r", [(1164, 195)], None, None, "side"),
    ("sqs", "b", "dlq", "t", [], None, None, "side"),
    ("dlq", "r", "alarm", "l", [], None, None, "side"),
    ("alarm", "r", "sns", "l", [], None, None, "side"),
    ("sfn", "b", "sns", "t", [], None, None, "side"),
    ("sns", "r", "subs", "l", [], None, None, "side"),
]

# (text, x, y, anchor)
EDGE_TEXTS = [
    ("PutItem", 640, 132, "middle"),
    ("GetItem", 640, 242, "middle"),
    ("UpdateItem (status)", 926, 330, "start"),
    ("UpdateItem (metadata)", 1068, 187, "start"),
    ("after 3 failed receives", 490, 690, "start"),
    ("msgs>=1", 589, 792, "middle"),
    ("alarm", 807, 792, "middle"),
    ("Publish", 926, 690, "start"),
    ("notify", 1042, 792, "middle"),
    ("GET /images/{id}", 262, 262, "middle"),
]

LEGEND = [
    "POST /uploads",
    "Presign Lambda returns URL",
    "PUT image to S3 (pre-signed)",
    "S3 ObjectCreated -> SQS",
    "Lambda polls SQS (batch of 10)",
    "StartExecution (one per image)",
    "Validate, then 3 parallel steps",
    "PutObject to processed/ prefix",
    "CloudFront reads via OAC",
    "Cached HTTPS to viewers",
]
LEGEND_BOX = (1308, 672, 230, 258)


def esc(text):
    return html.escape(text, quote=True)


# ----------------------------------------------------------------------------- SVG
def svg():
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
        'font-family="Liberation Sans, Arial, Helvetica, sans-serif">',
        '<defs>'
        '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto-start-reverse">'
        '<path d="M0,0 L10,5 L0,10 z" fill="#232F3E"/></marker>'
        '<marker id="arrow-side" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M0,0 L10,5 L0,10 z" fill="#6B7785"/></marker>'
        '</defs>',
        f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
        '<text x="20" y="34" font-size="22" font-weight="bold" fill="#232F3E">Serverless Image Processing Pipeline</text>',
        '<text x="20" y="56" font-size="13" fill="#687078">S3 + SQS + Lambda + Step Functions + DynamoDB + CloudFront + SNS</text>',
    ]

    for _gid, label, x, y, w, h, kind in GROUPS:
        if kind == "cloud":
            out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="none" stroke="#232F3E" stroke-width="2"/>')
            out.append(f'<text x="{x + 12}" y="{y + 22}" font-size="15" font-weight="bold" fill="#232F3E">{esc(label)}</text>')
        else:
            out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="#F7F9FA" stroke="#8C98A4" stroke-width="1.3" stroke-dasharray="7 5"/>')
            out.append(f'<text x="{x + 12}" y="{y + 22}" font-size="13" font-weight="bold" fill="#545B64">{esc(label)}</text>')

    # workers container
    wx, wy, ww, wh = WORKERS["x"], WORKERS["y"], WORKERS["w"], WORKERS["h"]
    out.append(f'<rect x="{wx}" y="{wy}" width="{ww}" height="{wh}" rx="8" fill="#FFF7EE" stroke="{COMPUTE}" stroke-width="1.8"/>')
    out.append(f'<text x="{wx + ww / 2}" y="{wy + 24}" font-size="13" font-weight="bold" fill="#232F3E" text-anchor="middle">Lambda workers</text>')
    out.append(f'<text x="{wx + ww / 2}" y="{wy + 40}" font-size="11" fill="#687078" text-anchor="middle">Python 3.12 + Pillow layer</text>')
    for name, sub, ox, oy in WORKER_FUNCS:
        cx, cy = wx + ox, wy + oy + 16
        out.append(f'<rect x="{cx - 24}" y="{cy - 24}" width="48" height="48" rx="6" fill="{COMPUTE}"/>')
        out.append(f'<text x="{cx}" y="{cy + 9}" font-size="26" font-weight="bold" fill="#ffffff" text-anchor="middle">\u03bb</text>')
        out.append(f'<text x="{cx}" y="{cy + 41}" font-size="12" font-weight="bold" fill="#232F3E" text-anchor="middle">{esc(name)}</text>')
        out.append(f'<text x="{cx}" y="{cy + 55}" font-size="10" fill="#687078" text-anchor="middle">{esc(sub)}</text>')
    out.append(f'<text x="{wx + ww / 2}" y="{wy + wh - 38}" font-size="11" fill="#687078" text-anchor="middle">Step Functions retries service errors,</text>')
    out.append(f'<text x="{wx + ww / 2}" y="{wy + wh - 24}" font-size="11" fill="#687078" text-anchor="middle">catches failures -> FAILED + SNS</text>')

    # edges
    for src, s_side, dst, d_side, wps, _badge, _pos, style in EDGES:
        pts = [anchor(src, s_side)] + wps + [anchor(dst, d_side)]
        d = " ".join(f"{'M' if i == 0 else 'L'}{px},{py}" for i, (px, py) in enumerate(pts))
        if style == "main":
            out.append(f'<path d="{d}" fill="none" stroke="#232F3E" stroke-width="2.5" marker-end="url(#arrow)"/>')
        else:
            out.append(f'<path d="{d}" fill="none" stroke="#6B7785" stroke-width="1.6" stroke-dasharray="6 4" marker-end="url(#arrow-side)"/>')

    # small edge texts
    for text, x, y, anchor_ in EDGE_TEXTS:
        width = len(text) * 5.6 + 8
        left = x - width / 2 if anchor_ == "middle" else x - 3
        out.append(f'<rect x="{left}" y="{y - 12}" width="{width}" height="16" fill="#ffffff" fill-opacity="0.9"/>')
        out.append(f'<text x="{x}" y="{y}" font-size="11" fill="#545B64" text-anchor="{anchor_}">{esc(text)}</text>')

    # cards
    for nid, (cx, cy, name, sub, colour, glyph, _icon, width) in NODES.items():
        x, y = cx - width / 2, cy - CARD_H / 2
        out.append(f'<rect x="{x}" y="{y}" width="{width}" height="{CARD_H}" rx="7" fill="#ffffff" stroke="#9AA5B1" stroke-width="1.5"/>')
        out.append(f'<rect x="{x + 8}" y="{cy - 17}" width="34" height="34" rx="5" fill="{colour}"/>')
        size = 18 if len(glyph) == 1 else 11
        out.append(f'<text x="{x + 25}" y="{cy + (6 if len(glyph) == 1 else 4)}" font-size="{size}" font-weight="bold" fill="#ffffff" text-anchor="middle">{esc(glyph)}</text>')
        out.append(f'<text x="{x + 49}" y="{cy - 3}" font-size="12.5" font-weight="bold" fill="#232F3E">{esc(name)}</text>')
        out.append(f'<text x="{x + 49}" y="{cy + 13}" font-size="10.5" fill="#687078">{esc(sub)}</text>')

    # numbered badges
    for _src, _s, _dst, _d, _w, badge, pos, _style in EDGES:
        if badge:
            bx, by = pos
            out.append(f'<circle cx="{bx}" cy="{by}" r="11" fill="#232F3E" stroke="#ffffff" stroke-width="2"/>')
            out.append(f'<text x="{bx}" y="{by + 4}" font-size="11" font-weight="bold" fill="#ffffff" text-anchor="middle">{badge}</text>')

    # legend
    lx, ly, lw, lh = LEGEND_BOX
    out.append(f'<rect x="{lx}" y="{ly}" width="{lw}" height="{lh}" rx="8" fill="#ffffff" stroke="#9AA5B1"/>')
    out.append(f'<text x="{lx + 12}" y="{ly + 22}" font-size="13" font-weight="bold" fill="#232F3E">Request flow</text>')
    for i, line in enumerate(LEGEND, start=1):
        y = ly + 22 + i * 20
        out.append(f'<circle cx="{lx + 20}" cy="{y - 4}" r="8" fill="#232F3E"/>')
        out.append(f'<text x="{lx + 20}" y="{y}" font-size="9.5" font-weight="bold" fill="#ffffff" text-anchor="middle">{i}</text>')
        out.append(f'<text x="{lx + 36}" y="{y}" font-size="11" fill="#232F3E">{esc(line)}</text>')
    out.append(f'<line x1="{lx + 12}" y1="{ly + lh - 18}" x2="{lx + 44}" y2="{ly + lh - 18}" stroke="#6B7785" stroke-width="1.6" stroke-dasharray="6 4"/>')
    out.append(f'<text x="{lx + 52}" y="{ly + lh - 14}" font-size="11" fill="#545B64">supporting flows (data, alarms)</text>')

    out.append("</svg>")
    return "\n".join(out)


# ----------------------------------------------------------------------------- draw.io
def drawio():
    cells = []

    def add(xml):
        cells.append(xml)

    def geometry(x, y, w, h):
        return f'<mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/>'

    for gid, label, x, y, w, h, kind in GROUPS:
        if kind == "cloud":
            style = ("rounded=1;arcSize=1;whiteSpace=wrap;html=1;fillColor=none;strokeColor=#232F3E;strokeWidth=2;"
                     "verticalAlign=top;align=left;spacingLeft=12;spacingTop=2;fontStyle=1;fontSize=15;fontColor=#232F3E;")
        else:
            style = ("rounded=1;arcSize=2;whiteSpace=wrap;html=1;fillColor=#F7F9FA;strokeColor=#8C98A4;dashed=1;dashPattern=7 5;"
                     "verticalAlign=top;align=left;spacingLeft=12;spacingTop=2;fontStyle=1;fontSize=13;fontColor=#545B64;")
        add(f'<mxCell id="{gid}" value="{esc(label)}" style="{style}" vertex="1" parent="1">{geometry(x, y, w, h)}</mxCell>')

    wx, wy, ww, wh = WORKERS["x"], WORKERS["y"], WORKERS["w"], WORKERS["h"]
    add(f'<mxCell id="workers" value="&lt;b&gt;Lambda workers&lt;/b&gt;&lt;br&gt;&lt;font style=&quot;font-size:11px&quot; color=&quot;#687078&quot;&gt;Python 3.12 + Pillow layer&lt;/font&gt;" '
        'style="rounded=1;arcSize=3;whiteSpace=wrap;html=1;fillColor=#FFF7EE;strokeColor=#ED7100;strokeWidth=2;verticalAlign=top;fontSize=13;fontColor=#232F3E;" '
        f'vertex="1" parent="1">{geometry(wx, wy, ww, wh)}</mxCell>')
    for i, (name, sub, ox, oy) in enumerate(WORKER_FUNCS):
        add(f'<mxCell id="worker{i}" value="&lt;b&gt;{esc(name)}&lt;/b&gt;&lt;br&gt;&lt;font style=&quot;font-size:10px&quot; color=&quot;#687078&quot;&gt;{esc(sub)}&lt;/font&gt;" '
            'style="sketch=0;outlineConnect=0;fontColor=#232F3E;fillColor=#ED7100;strokeColor=#ffffff;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;aspect=fixed;'
            'shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.lambda;" '
            f'vertex="1" parent="workers">{geometry(ox - 24, oy - 8, 48, 48)}</mxCell>')
    add(f'<mxCell id="workers_note" value="Step Functions retries service errors,&lt;br&gt;catches failures -&amp;gt; FAILED + SNS" '
        'style="text;html=1;align=center;verticalAlign=middle;fontSize=11;fontColor=#687078;" '
        f'vertex="1" parent="workers">{geometry(10, wh - 52, ww - 20, 40)}</mxCell>')

    for nid, (cx, cy, name, sub, colour, _glyph, icon, width) in NODES.items():
        value = f'&lt;b&gt;{esc(name)}&lt;/b&gt;&lt;br&gt;&lt;font style=&quot;font-size:10px&quot; color=&quot;#687078&quot;&gt;{esc(sub)}&lt;/font&gt;'
        add(f'<mxCell id="{nid}" value="{value}" '
            'style="rounded=1;arcSize=12;whiteSpace=wrap;html=1;align=left;verticalAlign=middle;spacingLeft=46;fillColor=#FFFFFF;strokeColor=#9AA5B1;strokeWidth=1.5;fontSize=12;fontColor=#232F3E;" '
            f'vertex="1" parent="1">{geometry(cx - width / 2, cy - CARD_H / 2, width, CARD_H)}</mxCell>')
        add(f'<mxCell id="{nid}_icon" value="" '
            f'style="sketch=0;outlineConnect=0;fontColor=#232F3E;fillColor={colour};strokeColor=#ffffff;dashed=0;html=1;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon={icon};" '
            f'vertex="1" parent="{nid}">{geometry(8, 12, 34, 34)}</mxCell>')

    for i, (src, s_side, dst, d_side, wps, _badge, _pos, style) in enumerate(EDGES, start=1):
        ex, ey = SIDE_FRAC[s_side]
        nx, ny = SIDE_FRAC[d_side]
        if style == "main":
            look = "endArrow=block;endFill=1;strokeWidth=2.5;strokeColor=#232F3E;"
        else:
            look = "endArrow=block;endFill=1;strokeWidth=1.6;strokeColor=#6B7785;dashed=1;dashPattern=6 4;"
        points = "".join(f'<mxPoint x="{px}" y="{py}"/>' for px, py in wps)
        points_xml = f'<Array as="points">{points}</Array>' if wps else ""
        add(f'<mxCell id="edge{i}" value="" '
            f'style="edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;{look}exitX={ex};exitY={ey};exitDx=0;exitDy=0;entryX={nx};entryY={ny};entryDx=0;entryDy=0;" '
            f'edge="1" parent="1" source="{src}" target="{dst}"><mxGeometry relative="1" as="geometry">{points_xml}</mxGeometry></mxCell>')

    for i, (text, x, y, anchor_) in enumerate(EDGE_TEXTS, start=1):
        width = int(len(text) * 6 + 10)
        left = x - width / 2 if anchor_ == "middle" else x - 3
        add(f'<mxCell id="label{i}" value="{esc(text)}" '
            'style="text;html=1;align=center;verticalAlign=middle;fontSize=11;fontColor=#545B64;" '
            f'vertex="1" parent="1">{geometry(left, y - 14, width, 18)}</mxCell>')

    for i, (_s, _a, _d, _b, _w, badge, pos, _style) in enumerate(EDGES, start=1):
        if badge:
            bx, by = pos
            add(f'<mxCell id="badge{badge}" value="{badge}" '
                'style="ellipse;whiteSpace=wrap;html=1;aspect=fixed;fillColor=#232F3E;strokeColor=#ffffff;strokeWidth=2;fontColor=#ffffff;fontStyle=1;fontSize=11;" '
                f'vertex="1" parent="1">{geometry(bx - 11, by - 11, 22, 22)}</mxCell>')

    lx, ly, lw, lh = LEGEND_BOX
    legend_html = "&lt;b&gt;Request flow&lt;/b&gt;&lt;br&gt;" + "&lt;br&gt;".join(f"{i}. {esc(line)}" for i, line in enumerate(LEGEND, start=1))
    legend_html += "&lt;br&gt;&lt;br&gt;&lt;i&gt;Dashed lines: supporting flows (data, alarms)&lt;/i&gt;"
    add(f'<mxCell id="legend" value="{legend_html}" '
        'style="rounded=1;arcSize=3;whiteSpace=wrap;html=1;align=left;verticalAlign=top;spacingLeft=10;spacingTop=6;fillColor=#FFFFFF;strokeColor=#9AA5B1;fontSize=11;fontColor=#232F3E;" '
        f'vertex="1" parent="1">{geometry(lx, ly, lw, lh)}</mxCell>')
    add('<mxCell id="title" value="&lt;b&gt;&lt;font style=&quot;font-size:22px&quot;&gt;Serverless Image Processing Pipeline&lt;/font&gt;&lt;/b&gt;&lt;br&gt;'
        '&lt;font color=&quot;#687078&quot; style=&quot;font-size:13px&quot;&gt;S3 + SQS + Lambda + Step Functions + DynamoDB + CloudFront + SNS&lt;/font&gt;" '
        f'style="text;html=1;align=left;verticalAlign=top;" vertex="1" parent="1">{geometry(20, 12, 640, 52)}</mxCell>')

    body = "\n        ".join(cells)
    return (
        '<mxfile host="app.diagrams.net" agent="generate_diagram.py" version="24.0.0">\n'
        '  <diagram id="architecture" name="Architecture">\n'
        f'    <mxGraphModel dx="{W}" dy="{H}" grid="1" gridSize="10" guides="1" tooltips="1" connect="1" arrows="1" fold="1" '
        f'page="1" pageScale="1" pageWidth="{W}" pageHeight="{H}" math="0" shadow="0">\n'
        '      <root>\n'
        '        <mxCell id="0"/>\n'
        '        <mxCell id="1" parent="0"/>\n'
        f'        {body}\n'
        '      </root>\n'
        '    </mxGraphModel>\n'
        '  </diagram>\n'
        '</mxfile>\n'
    )


def main():
    with open(os.path.join(OUT, "architecture.svg"), "w", encoding="utf-8") as handle:
        handle.write(svg())
    with open(os.path.join(OUT, "architecture.drawio"), "w", encoding="utf-8") as handle:
        handle.write(drawio())
    print("wrote architecture.svg and architecture.drawio")
    converter = shutil.which("rsvg-convert")
    if converter:
        subprocess.run([converter, "-z", "2", "-o", os.path.join(OUT, "architecture.png"), os.path.join(OUT, "architecture.svg")], check=True)
        print("wrote architecture.png")
    else:
        print("rsvg-convert not found: export architecture.drawio to PNG from draw.io instead")


if __name__ == "__main__":
    main()
