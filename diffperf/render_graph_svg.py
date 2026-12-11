"""Generate a clean, presentation-grade 16:9 SVG compute graph for Qwen3-0.6B Prefill-128."""

import os
from typing import List, Tuple

OUT_SVG = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "qwen3_0.6b_prefill_compute_graph.svg")
)

# Color palettes by execution unit
STYLES = {
    "io":        {"fill": "#ECEFF1", "stroke": "#546E7A", "badge": "#546E7A", "text": "#263238"},
    "cute_i8":   {"fill": "#E3F2FD", "stroke": "#1565C0", "badge": "#1565C0", "text": "#0D47A1"},
    "cute_bf16": {"fill": "#FFF3E0", "stroke": "#EF6C00", "badge": "#EF6C00", "text": "#E65100"},
    "vpu":       {"fill": "#E8F5E9", "stroke": "#2E7D32", "badge": "#2E7D32", "text": "#1B5E20"},
}


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def box(
    x: int,
    y: int,
    w: int,
    h: int,
    title: str,
    badge: str,
    line1: str,
    line2: str,
    kind: str,
) -> str:
    st = STYLES[kind]
    bw = max(52, len(badge) * 6 + 12)
    return f"""
    <g>
      <rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" ry="10"
            fill="{st['fill']}" stroke="{st['stroke']}" stroke-width="2" filter="url(#shadow)"/>
      <rect x="{x + w - bw - 6}" y="{y + 6}" width="{bw}" height="18" rx="9" ry="9"
            fill="{st['badge']}"/>
      <text x="{x + w - bw/2 - 6:.1f}" y="{y + 18.5:.1f}" font-size="10" font-weight="700"
            fill="#FFFFFF" text-anchor="middle" font-family="Inter,DejaVu Sans,Arial,sans-serif">{esc(badge)}</text>
      <text x="{x + 10}" y="{y + 20}" font-size="13" font-weight="700"
            fill="{st['text']}" font-family="Inter,DejaVu Sans,Arial,sans-serif">{esc(title)}</text>
      <text x="{x + 10}" y="{y + 37}" font-size="10.5" fill="#37474F"
            font-family="JetBrains Mono,DejaVu Sans Mono,monospace">{esc(line1)}</text>
      <text x="{x + 10}" y="{y + 52}" font-size="10" fill="#546E7A"
            font-family="Inter,DejaVu Sans,Arial,sans-serif">{esc(line2)}</text>
    </g>"""


def arrow_path(points: List[Tuple[float, float]], dashed: bool = False, color: str = "#455A64", label: str = "", lx: float = 0, ly: float = 0) -> str:
    d = "M " + " L ".join(f"{px:.1f},{py:.1f}" for px, py in points)
    dash = ' stroke-dasharray="6,4"' if dashed else ""
    marker = "url(#arrow-dash)" if dashed else "url(#arrow)"
    out = f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.8"{dash} marker-end="{marker}"/>'
    if label:
        out += (
            f'<text x="{lx:.1f}" y="{ly:.1f}" font-size="10" fill="{color}" '
            f'font-family="Inter,DejaVu Sans,Arial,sans-serif" text-anchor="middle">{esc(label)}</text>'
        )
    return out


def build_svg() -> str:
    W, H = 1660, 960
    parts: List[str] = []

    parts.append(f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
  <defs>
    <filter id="shadow" x="-5%" y="-5%" width="112%" height="115%">
      <feDropShadow dx="0" dy="2" stdDeviation="2.5" flood-color="#000000" flood-opacity="0.08"/>
    </filter>
    <marker id="arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
      <path d="M 0 1 L 10 5 L 0 9 z" fill="#455A64"/>
    </marker>
    <marker id="arrow-dash" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
      <path d="M 0 1 L 10 5 L 0 9 z" fill="#78909C"/>
    </marker>
  </defs>

  <rect width="{W}" height="{H}" fill="#FAFAFA"/>

  <!-- Header -->
  <rect x="0" y="0" width="{W}" height="64" fill="#1E293B"/>
  <text x="28" y="30" font-size="20" font-weight="700" fill="#FFFFFF" font-family="Inter,DejaVu Sans,Arial,sans-serif">
    Qwen3-0.6B Prefill-128 Runtime Compute Graph (26-Node Transformer Block)
  </text>
  <text x="28" y="50" font-size="12" fill="#CBD5E1" font-family="Inter,DejaVu Sans,Arial,sans-serif">
    XSAI MinimalMatrixConfig | llama.cpp -fa 0 | Weight Q8_0 / Act F32 / KV F16 (kv_len=256) | Cycles = 3-Layer Sum (Oracle vs FPGA Baseline 309.2M)
  </text>

  <!-- Legend -->
  <g transform="translate(1080, 16)">
    <rect x="0" y="4" width="14" height="14" rx="3" fill="#E3F2FD" stroke="#1565C0" stroke-width="2"/>
    <text x="20" y="15" font-size="11.5" fill="#F8FAFC" font-family="Inter,DejaVu Sans,Arial,sans-serif">CUTE INT8 (512 MAC/c)</text>
    <rect x="175" y="4" width="14" height="14" rx="3" fill="#FFF3E0" stroke="#EF6C00" stroke-width="2"/>
    <text x="195" y="15" font-size="11.5" fill="#F8FAFC" font-family="Inter,DejaVu Sans,Arial,sans-serif">CUTE BF16 (256 MAC/c)</text>
    <rect x="355" y="4" width="14" height="14" rx="3" fill="#E8F5E9" stroke="#2E7D32" stroke-width="2"/>
    <text x="375" y="15" font-size="11.5" fill="#F8FAFC" font-family="Inter,DejaVu Sans,Arial,sans-serif">CPU / RVV VPU (F32)</text>
    <line x1="0" y1="32" x2="26" y2="32" stroke="#94A3B8" stroke-width="2" stroke-dasharray="5,3"/>
    <text x="32" y="36" font-size="11" fill="#CBD5E1" font-family="Inter,DejaVu Sans,Arial,sans-serif">Residual Skip Connection</text>
    <rect x="195" y="24" width="18" height="14" rx="3" fill="none" stroke="#F59E0B" stroke-width="1.8" stroke-dasharray="4,3"/>
    <text x="219" y="36" font-size="11" fill="#CBD5E1" font-family="Inter,DejaVu Sans,Arial,sans-serif">2-Stream Async Overlap Region</text>
  </g>
''')

    # Stage Containers
    # Left panel: Attention Block (x=24..1085, y=82..938)
    parts.append('''
  <!-- Container: Attention Block -->
  <rect x="24" y="82" width="1064" height="856" rx="14" fill="#FFFFFF" stroke="#CBD5E1" stroke-width="1.5"/>
  <text x="42" y="106" font-size="14" font-weight="700" fill="#1E293B" font-family="Inter,DejaVu Sans,Arial,sans-serif">
    PART A: Attention Block (Nodes 1 - 19)
  </text>

  <!-- Container: FFN Block -->
  <rect x="1108" y="82" width="528" height="856" rx="14" fill="#FFFFFF" stroke="#CBD5E1" stroke-width="1.5"/>
  <text x="1126" y="106" font-size="14" font-weight="700" fill="#1E293B" font-family="Inter,DejaVu Sans,Arial,sans-serif">
    PART B: FFN SwiGLU Block (Nodes 20 - 26)
  </text>

  <!-- 2-stream overlap highlight boxes -->
  <rect x="52" y="318" width="666" height="316" rx="10" fill="#FFFBEB" fill-opacity="0.55" stroke="#F59E0B" stroke-width="1.5" stroke-dasharray="6,4"/>
  <text x="64" y="624" font-size="10.5" font-weight="600" fill="#B45309" font-family="Inter,DejaVu Sans,Arial,sans-serif">
    2-Stream Overlap: Q post-proc (VPU) || v_proj &amp; k_proj (CUTE)  ;  v_cache_write (VPU) || kq (CUTE)
  </text>
''')

    bw, bh = 200, 62

    # --- PART A: Attention Block ---
    # Row 0: Embedding -> attn_norm_rms -> attn_norm_scale
    parts.append(box(64, 122, 230, bh, "0. embedding", "GET_ROWS", "Q8_0 [1024x151936]->F32", "1x init: 0.61M~0.79M", "io"))
    parts.append(box(350, 122, 210, bh, "1. attn_norm_rms", "RMS_NORM", "F32 [128x1024]", "Ora 0.12M | FPGA 4.03M", "vpu"))
    parts.append(box(620, 122, 220, bh, "2. attn_norm_scale", "MUL", "F32 [128x1024]*[1024]", "Ora 0.12M | FPGA 3.58M", "vpu"))

    # Q / K / V 3 parallel columns
    qx, kx, vx = 64, 286, 508
    # Row 1: Q / K / V projections (y=222)
    parts.append(box(qx, 224, bw, bh, "3. q_proj", "CUTE INT8", "M2048 x N128 x K1024", "Ora 2.21M | FPGA 7.49M", "cute_i8"))
    parts.append(box(kx, 224, bw, bh, "8. k_proj", "CUTE INT8", "M1024 x N128 x K1024", "Ora 1.21M | FPGA 3.10M", "cute_i8"))
    parts.append(box(vx, 224, bw, bh, "7. v_proj", "CUTE INT8", "M1024 x N128 x K1024", "Ora 1.21M | FPGA 3.27M", "cute_i8"))

    # Row 2..5: Q post-proc, K post-proc, V cache write
    parts.append(box(qx, 332, bw, bh, "4. q_norm_rms", "RMS_NORM", "F32 [128x16x128]", "Ora 0.25M | FPGA 8.06M", "vpu"))
    parts.append(box(qx, 412, bw, bh, "5. q_norm_scale", "MUL", "F32 [128x16x128]*[128]", "Ora 0.25M | FPGA 9.97M", "vpu"))
    parts.append(box(qx, 492, bw, bh, "6. q_rope", "ROPE", "F32 [128x16x128]", "Ora 0.25M | FPGA 7.81M", "vpu"))

    parts.append(box(kx, 332, bw, bh, "9. k_norm_rms", "RMS_NORM", "F32 [128x8x128]", "Ora 0.12M | FPGA 4.03M", "vpu"))
    parts.append(box(kx, 412, bw, bh, "10. k_norm_scale", "MUL", "F32 [128x8x128]*[128]", "Ora 0.12M | FPGA 3.69M", "vpu"))
    parts.append(box(kx, 492, bw, bh, "11. k_rope", "ROPE", "F32 [128x8x128]", "Ora 0.12M | FPGA 4.43M", "vpu"))
    parts.append(box(kx, 654, bw, bh, "12. k_cache_write", "SET_ROWS", "F32->F16 [128x1024]", "Ora 0.10M | FPGA 1.21M", "vpu"))

    parts.append(box(vx, 412, bw, bh, "13. v_cache_write", "SET_ROWS", "F32->F16 scatter 131K", "Ora 0.22M | FPGA 21.96M", "vpu"))

    # Right column of Part A: Attention Core -> o_proj -> attn_residual (x=790, w=265)
    ax, aw = 790, 265
    parts.append(box(ax, 250, aw, bh, "14. kq", "CUTE BF16", "B16 x M256 x N128 x K128", "Ora 1.75M | FPGA 54.05M (#1)", "cute_bf16"))
    parts.append(box(ax, 354, aw, bh, "15. attn_softmax", "SOFT_MAX", "F32 [16x128x256] + mask", "Ora 1.97M | FPGA 39.75M (#3)", "vpu"))
    parts.append(box(ax, 458, aw, bh, "16. kqv", "CUTE BF16", "B16 x M128 x N128 x K256", "Ora 1.88M | FPGA 52.96M (#2)", "cute_bf16"))
    parts.append(box(ax, 562, aw, bh, "17. attention_reorder", "CONT", "F32 [128x16x128]->[128x2048]", "Ora 0.25M | FPGA 3.00M", "vpu"))
    parts.append(box(ax, 666, aw, bh, "18. o_proj", "CUTE INT8", "M1024 x N128 x K2048", "Ora 2.21M | FPGA 8.07M", "cute_i8"))
    parts.append(box(ax, 790, aw, bh, "19. attn_residual", "ADD", "F32 h0 + o_proj [128x1024]", "Ora 0.18M | FPGA 4.97M", "vpu"))

    # --- Arrows in Part A ---
    parts.append(arrow_path([(294, 153), (350, 153)]))
    parts.append(arrow_path([(560, 153), (620, 153)]))
    # attn_norm_scale fan-out to q_proj, k_proj, v_proj
    parts.append(arrow_path([(730, 184), (730, 202), (164, 202), (164, 224)]))
    parts.append(arrow_path([(386, 202), (386, 224)]))
    parts.append(arrow_path([(608, 202), (608, 224)]))

    # Q chain
    parts.append(arrow_path([(164, 286), (164, 332)]))
    parts.append(arrow_path([(164, 394), (164, 412)]))
    parts.append(arrow_path([(164, 474), (164, 492)]))

    # K chain
    parts.append(arrow_path([(386, 286), (386, 332)]))
    parts.append(arrow_path([(386, 394), (386, 412)]))
    parts.append(arrow_path([(386, 474), (386, 492)]))
    parts.append(arrow_path([(386, 554), (386, 654)]))

    # V chain
    parts.append(arrow_path([(608, 286), (608, 412)]))

    # Q_rope & k_cache_write -> kq
    parts.append(arrow_path([(164, 554), (164, 756), (748, 756), (748, 272), (790, 272)], label="Q [16x128x128]", lx=450, ly=748))
    parts.append(arrow_path([(486, 685), (734, 685), (734, 292), (790, 292)], label="K_cache F16 [8x256x128]", lx=610, ly=677))

    # v_cache_write -> kqv
    parts.append(arrow_path([(708, 443), (762, 443), (762, 489), (790, 489)], label="V F16", lx=742, ly=435))

    # Attention core chain
    parts.append(arrow_path([(922, 312), (922, 354)]))
    parts.append(arrow_path([(922, 416), (922, 458)]))
    parts.append(arrow_path([(922, 520), (922, 562)]))
    parts.append(arrow_path([(922, 624), (922, 666)]))
    parts.append(arrow_path([(922, 728), (922, 790)]))

    # Residual skip h0: tap from h0 bus between embedding and attn_norm_rms -> bottom rail -> attn_residual
    parts.append(arrow_path([(322, 153), (322, 112), (40, 112), (40, 886), (922, 886), (922, 852)], dashed=True, color="#78909C", label="Residual Skip h0: F32 [128x1024]", lx=480, ly=878))

    # --- PART B: FFN SwiGLU Block ---
    fx_mid = 1372
    parts.append(box(1252, 134, 240, bh, "20. ffn_norm_rms", "RMS_NORM", "F32 [128x1024]", "Ora 0.12M | FPGA 4.03M", "vpu"))
    parts.append(box(1252, 232, 240, bh, "21. ffn_norm_scale", "MUL", "F32 [128x1024]*[1024]", "Ora 0.12M | FPGA 3.57M", "vpu"))

    # Parallel Gate / Up
    parts.append(box(1134, 344, 224, bh, "22. ffn_gate", "CUTE INT8", "M3072 x N128 x K1024", "Ora 3.25M | FPGA 9.61M", "cute_i8"))
    parts.append(box(1386, 344, 224, bh, "23. ffn_up", "CUTE INT8", "M3072 x N128 x K1024", "Ora 3.25M | FPGA 8.22M", "cute_i8"))

    parts.append(box(1242, 464, 260, bh, "24. ffn_swiglu", "GLU", "SiLU(gate) * up [128x3072]", "Ora 0.59M | FPGA 21.94M", "vpu"))
    parts.append(box(1242, 580, 260, bh, "25. ffn_down", "CUTE INT8", "M1024 x N128 x K3072", "Ora 3.25M | FPGA 11.42M", "cute_i8"))
    parts.append(box(1242, 704, 260, bh, "26. ffn_residual", "ADD", "F32 h1 + ffn_down [128x1024]", "Ora 0.18M | FPGA 4.97M", "vpu"))
    parts.append(box(1262, 822, 220, 52, "Next Layer (x28)", "OUTPUT", "F32 [128x1024]", "", "io"))

    # Connect Part A attn_residual -> Part B ffn_norm_rms
    parts.append(arrow_path([(1055, 821), (1076, 821), (1076, 165), (1252, 165)], label="h1: F32 [128x1024]", lx=1170, ly=156))

    # FFN internal arrows
    parts.append(arrow_path([(1372, 196), (1372, 232)]))
    parts.append(arrow_path([(1372, 294), (1372, 318), (1246, 318), (1246, 344)]))
    parts.append(arrow_path([(1372, 318), (1498, 318), (1498, 344)]))
    parts.append(arrow_path([(1246, 406), (1246, 436), (1330, 436), (1330, 464)]))
    parts.append(arrow_path([(1498, 406), (1498, 436), (1414, 436), (1414, 464)]))
    parts.append(arrow_path([(1372, 526), (1372, 580)]))
    parts.append(arrow_path([(1372, 642), (1372, 704)]))
    parts.append(arrow_path([(1372, 766), (1372, 822)]))

    # Residual skip h1: tap from h1 bus before ffn_norm_rms -> top-right rail -> ffn_residual
    parts.append(arrow_path([(1218, 165), (1218, 118), (1618, 118), (1618, 735), (1502, 735)], dashed=True, color="#78909C", label="Skip h1", lx=1586, ly=450))

    parts.append("</svg>\n")
    return "\n".join(parts)


if __name__ == "__main__":
    svg_text = build_svg()
    with open(OUT_SVG, "w", encoding="utf-8") as f:
        f.write(svg_text)
    print(f"[OK] Generated SVG compute graph -> {OUT_SVG} ({len(svg_text)} bytes)")
