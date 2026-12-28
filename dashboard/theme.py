"""CohortProof Design System — CSS, local SVG brand assets, and HTML helpers.

Visual identity:
- Crisp alabaster light canvas (#F7F8FA) with pure white surfaces (#FFFFFF) and
  architectural hairline borders (#E4E8EF).
- Deep midnight navy (#0B1220) for primary text, authoritative headers, and
  navigation shell.
- Restrained clinical teal (#0D7C7B) for verified / trustworthy states and active
  accents.
- Amber (#B45309) for data-quality warnings and partial provenance.
- Crimson (#B91C1C) reserved strictly for genuine errors / failed stages.
- Editorial typography: IBM Plex Sans + IBM Plex Mono (tabular numerals).
- Lightweight CSS entrance/hover transitions with full `prefers-reduced-motion` support.
"""

from __future__ import annotations

import html
from functools import lru_cache
from pathlib import Path
from typing import Any

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
LOGO_MARK_PATH = ASSETS_DIR / "cohortproof_mark.svg"
_LOGO_FILES: dict[str, Path] = {
    "mark": LOGO_MARK_PATH,
    "light": ASSETS_DIR / "cohortproof_logo_light.svg",
    "dark": ASSETS_DIR / "cohortproof_logo_dark.svg",
}


@lru_cache(maxsize=4)
def load_logo_svg(variant: str = "dark") -> str:
    """Load a local CohortProof SVG asset as clean inline markup (no external URLs)."""
    path = _LOGO_FILES.get(variant)
    if path is None:
        raise ValueError(f"Unknown logo variant: {variant}")
    return path.read_text(encoding="utf-8").strip()


PALETTE = {
    "navy_950": "#0B1220",
    "navy_900": "#111C31",
    "navy_800": "#1B2942",
    "navy_700": "#2A3B5C",
    "canvas": "#F7F8FA",
    "surface": "#FFFFFF",
    "surface_subtle": "#F8FAFC",
    "border": "#E4E8EF",
    "border_strong": "#CBD5E1",
    "ink": "#0B1220",
    "ink_secondary": "#334155",
    "ink_muted": "#64748B",
    "teal": "#0D7C7B",
    "teal_dark": "#085453",
    "teal_soft": "#E6F4F3",
    "amber": "#B45309",
    "amber_soft": "#FEF3C7",
    "amber_border": "#F59E0B",
    "red": "#B91C1C",
    "red_soft": "#FEE2E2",
    "red_border": "#EF4444",
    "slate_soft": "#E2E8F0",
}

CLINTRACE_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans:wght@400;500;600;700&display=swap');

:root {
  --ct-navy: #0B1220;
  --ct-navy-elev: #111C31;
  --ct-navy-line: #1E2F4D;
  --ct-canvas: #F7F8FA;
  --ct-surface: #FFFFFF;
  --ct-border: #E4E8EF;
  --ct-border-strong: #CBD5E1;
  --ct-ink: #0B1220;
  --ct-ink-2: #334155;
  --ct-muted: #64748B;
  --ct-teal: #0D7C7B;
  --ct-teal-soft: #E6F4F3;
  --ct-amber: #B45309;
  --ct-amber-soft: #FEF3C7;
  --ct-red: #B91C1C;
  --ct-red-soft: #FEE2E2;
  --ct-radius: 8px;
  --ct-radius-sm: 6px;
  --ct-shadow-sm: 0 1px 2px rgba(11, 18, 32, 0.03), 0 1px 3px rgba(11, 18, 32, 0.04);
  --ct-shadow-md: 0 6px 16px rgba(11, 18, 32, 0.07);
  --ct-ease: cubic-bezier(0.22, 1, 0.36, 1);
  --ct-font-sans: 'IBM Plex Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
  --ct-font-mono: 'IBM Plex Mono', 'SFMono-Regular', Menlo, monospace;
}

/* Restrained entrance keyframes (no continuous or distracting loops) */
@keyframes ctFadeIn {
  from { opacity: 0; }
  to { opacity: 1; }
}
@keyframes ctRiseIn {
  from { opacity: 0; transform: translateY(8px); }
  to { opacity: 1; transform: translateY(0); }
}

html, body, [class*="css"] {
  font-family: var(--ct-font-sans);
  color: var(--ct-ink);
  -webkit-font-smoothing: antialiased;
}

/* Main workspace background & disciplined width */
.stApp {
  background-color: var(--ct-canvas);
}

.block-container {
  padding-top: 3.85rem !important;
  padding-bottom: 3rem !important;
  padding-left: 2.25rem !important;
  padding-right: 2.25rem !important;
  max-width: 1320px !important;
  animation: ctFadeIn 320ms var(--ct-ease) both;
}

@media (max-width: 900px) {
  .block-container {
    padding-left: 1.15rem !important;
    padding-right: 1.15rem !important;
    padding-top: 3.6rem !important;
  }
}

/* Keep Streamlit's fixed top toolbar cleanly separated above all cards & hero panels */
#MainMenu { visibility: hidden; }
footer { visibility: hidden; }
header[data-testid="stHeader"] {
  background: rgba(247, 248, 250, 0.94) !important;
  border-bottom: 1px solid var(--ct-border);
  backdrop-filter: blur(6px);
}

/* Responsive stacking for Streamlit column rows on smaller laptops & tablets */
@media (max-width: 1080px) {
  div[data-testid="stHorizontalBlock"] {
    flex-wrap: wrap !important;
    gap: 0.75rem !important;
  }
  div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] {
    min-width: calc(50% - 0.5rem) !important;
    flex: 1 1 calc(50% - 0.5rem) !important;
  }
}
@media (max-width: 768px) {
  div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] {
    min-width: 100% !important;
    flex: 1 1 100% !important;
  }
}

/* Midnight Navy Command Sidebar */
section[data-testid="stSidebar"] {
  background-color: var(--ct-navy);
  border-right: 1px solid var(--ct-navy-line);
}

section[data-testid="stSidebar"] > div:first-child {
  padding-top: 1.1rem;
}

section[data-testid="stSidebar"] * {
  color: #E2E8F0;
}

section[data-testid="stSidebar"] .stRadio > div[role="radiogroup"] {
  gap: 0.22rem;
}

section[data-testid="stSidebar"] .stRadio label {
  background: transparent;
  border: 1px solid transparent;
  border-left: 3px solid transparent;
  border-radius: var(--ct-radius-sm);
  padding: 0.52rem 0.72rem;
  margin-bottom: 1px;
  transition: background-color 180ms var(--ct-ease), border-color 180ms var(--ct-ease), color 180ms var(--ct-ease);
  cursor: pointer;
}

section[data-testid="stSidebar"] .stRadio label:hover {
  background: #142036;
  border-color: #1E2F4D;
  border-left-color: #2A446E;
}

section[data-testid="stSidebar"] .stRadio label:has(input:checked) {
  background: rgba(13, 124, 123, 0.20);
  border-color: rgba(45, 212, 191, 0.22);
  border-left-color: #2DD4BF;
}

section[data-testid="stSidebar"] .stRadio label:has(input:checked) p {
  color: #FFFFFF !important;
  font-weight: 600;
}

section[data-testid="stSidebar"] .stRadio input[type="radio"] {
  display: none;
}

section[data-testid="stSidebar"] .stButton > button {
  background: #152238;
  color: #F1F5F9;
  border: 1px solid #2A3D5E;
  border-radius: var(--ct-radius-sm);
  font-weight: 500;
  font-size: 0.83rem;
  width: 100%;
  transition: background-color 180ms var(--ct-ease), border-color 180ms var(--ct-ease), transform 160ms var(--ct-ease);
}

section[data-testid="stSidebar"] .stButton > button:hover {
  background: var(--ct-teal);
  border-color: var(--ct-teal);
  color: #FFFFFF;
}

section[data-testid="stSidebar"] .stButton > button:active {
  transform: scale(0.985);
}

/* Sidebar Brand with Local SVG Lockup */
.ct-brand {
  padding: 0.2rem 0.1rem 0.95rem 0.1rem;
  border-bottom: 1px solid var(--ct-navy-line);
  margin-bottom: 0.95rem;
}
.ct-brand-logo {
  display: block;
  width: 100%;
  line-height: 0;
}
.ct-brand-logo svg {
  width: 188px;
  max-width: 100%;
  height: auto;
  display: block;
}
.ct-brand-sub {
  font-size: 0.69rem;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: #8BA0BF !important;
  margin-top: 0.5rem;
  padding-left: 2px;
}
.ct-nav-label {
  font-size: 0.68rem;
  letter-spacing: 0.09em;
  text-transform: uppercase;
  color: #6B82A3 !important;
  font-weight: 600;
  margin: 0.8rem 0 0.35rem 0.25rem;
}
.ct-side-footer {
  margin-top: 1.4rem;
  padding-top: 0.9rem;
  border-top: 1px solid #1E2C47;
  font-size: 0.75rem;
  color: #8BA0BF !important;
  line-height: 1.45;
}
.ct-side-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 0.38rem;
  font-size: 0.76rem;
}
.ct-side-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  margin-right: 0.38rem;
}

/* Command Hero Header — restrained architectural navy, zero heavy gradients */
.ct-hero {
  background-color: #0E172A;
  border: 1px solid var(--ct-navy-line);
  border-top: 3px solid var(--ct-teal);
  border-radius: var(--ct-radius);
  padding: 1.5rem 1.75rem;
  margin-bottom: 1.15rem;
  color: #F8FAFC;
  box-shadow: var(--ct-shadow-sm);
  animation: ctRiseIn 380ms var(--ct-ease) both;
}
.ct-hero-kicker {
  font-family: var(--ct-font-mono);
  font-size: 0.70rem;
  text-transform: uppercase;
  letter-spacing: 0.1em;
  color: #5EEAD4;
  margin-bottom: 0.42rem;
}
.ct-hero-title {
  font-size: 1.56rem;
  font-weight: 700;
  letter-spacing: -0.025em;
  line-height: 1.22;
  color: #FFFFFF;
  margin: 0 0 0.42rem 0;
}
.ct-hero-sub {
  font-size: 0.91rem;
  color: #CBD5E1;
  max-width: 740px;
  line-height: 1.5;
  margin: 0;
}
.ct-hero-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.45rem;
  margin-top: 1.05rem;
}

/* Section Heading */
.ct-page-head {
  margin-bottom: 1.1rem;
  padding-bottom: 0.75rem;
  border-bottom: 1px solid var(--ct-border);
  animation: ctRiseIn 320ms var(--ct-ease) both;
}
.ct-page-kicker {
  font-family: var(--ct-font-mono);
  font-size: 0.69rem;
  letter-spacing: 0.09em;
  text-transform: uppercase;
  color: var(--ct-teal);
  font-weight: 600;
}
.ct-page-title {
  font-size: 1.4rem;
  font-weight: 700;
  letter-spacing: -0.022em;
  color: var(--ct-ink);
  margin: 0.16rem 0 0.2rem 0;
}
.ct-page-desc {
  font-size: 0.89rem;
  color: var(--ct-muted);
  margin: 0;
  line-height: 1.45;
}

.ct-section-label {
  font-size: 0.72rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.085em;
  color: var(--ct-ink-2);
  margin: 1.35rem 0 0.6rem 0;
  animation: ctFadeIn 340ms var(--ct-ease) both;
}

/* Cards */
.ct-card {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius);
  padding: 1.1rem 1.2rem;
  box-shadow: var(--ct-shadow-sm);
  height: 100%;
  min-width: 0;
  max-width: 100%;
  overflow-wrap: anywhere;
  word-break: break-word;
  box-sizing: border-box;
  transition: transform 200ms var(--ct-ease), border-color 200ms var(--ct-ease), box-shadow 200ms var(--ct-ease);
  animation: ctRiseIn 380ms var(--ct-ease) both;
}
.ct-card:hover {
  border-color: var(--ct-border-strong);
  box-shadow: var(--ct-shadow-md);
}
.ct-card-kpi:hover {
  transform: translateY(-2.5px);
}
.ct-card-accent-teal { border-top: 3px solid var(--ct-teal); }
.ct-card-accent-amber { border-top: 3px solid var(--ct-amber); }
.ct-card-accent-red { border-top: 3px solid var(--ct-red); }
.ct-card-accent-navy { border-top: 3px solid var(--ct-navy); }

.ct-kpi-label {
  font-size: 0.72rem;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: var(--ct-muted);
  font-weight: 600;
  margin-bottom: 0.45rem;
}
.ct-kpi-value {
  font-family: var(--ct-font-mono);
  font-size: clamp(1.18rem, 1.75vw, 1.62rem);
  font-weight: 600;
  color: var(--ct-ink);
  font-variant-numeric: tabular-nums;
  line-height: 1.18;
  letter-spacing: -0.02em;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.ct-kpi-sub {
  font-size: 0.78rem;
  color: var(--ct-muted);
  margin-top: 0.35rem;
  line-height: 1.38;
  overflow-wrap: break-word;
}

/* Badges — always wrap gracefully inside narrow columns */
.ct-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.22rem 0.56rem;
  border-radius: 4px;
  font-family: var(--ct-font-mono);
  font-size: 0.70rem;
  font-weight: 600;
  letter-spacing: 0.025em;
  line-height: 1.28;
  border: 1px solid transparent;
  white-space: normal;
  overflow-wrap: anywhere;
  word-break: break-word;
  max-width: 100%;
  box-sizing: border-box;
}
.ct-badge-teal {
  background: #E6F4F3;
  color: #085453;
  border-color: #B6DDD9;
}
.ct-badge-teal-dark {
  background: rgba(13, 124, 123, 0.24);
  color: #99F6EE;
  border-color: rgba(45, 212, 191, 0.35);
}
.ct-badge-amber {
  background: #FEF3C7;
  color: #92400E;
  border-color: #FCD34D;
}
.ct-badge-red {
  background: #FEE2E2;
  color: #991B1B;
  border-color: #FCA5A5;
}
.ct-badge-slate {
  background: #E2E8F0;
  color: #334155;
  border-color: #CBD5E1;
}
.ct-badge-navy-ghost {
  background: rgba(255, 255, 255, 0.08);
  color: #E2E8F0;
  border-color: rgba(255, 255, 255, 0.16);
}

/* Pipeline Stepper */
.ct-pipeline-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0.75rem;
  margin-bottom: 1rem;
}
@media (max-width: 960px) {
  .ct-pipeline-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 560px) {
  .ct-pipeline-grid { grid-template-columns: 1fr; }
}
.ct-stage {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius);
  padding: 1rem 1.05rem;
  position: relative;
  box-shadow: var(--ct-shadow-sm);
  transition: transform 200ms var(--ct-ease), border-color 200ms var(--ct-ease), box-shadow 200ms var(--ct-ease);
  animation: ctRiseIn 400ms var(--ct-ease) both;
}
.ct-stage:nth-child(2) { animation-delay: 45ms; }
.ct-stage:nth-child(3) { animation-delay: 90ms; }
.ct-stage:nth-child(4) { animation-delay: 135ms; }
.ct-stage:hover {
  transform: translateY(-2.5px);
  border-color: var(--ct-border-strong);
  box-shadow: var(--ct-shadow-md);
}
.ct-stage-ok { border-left: 4px solid var(--ct-teal); }
.ct-stage-warn { border-left: 4px solid var(--ct-amber); }
.ct-stage-fail { border-left: 4px solid var(--ct-red); }
.ct-stage-na { border-left: 4px solid #94A3B8; }
.ct-stage-num {
  font-family: var(--ct-font-mono);
  font-size: 0.68rem;
  color: var(--ct-muted);
  text-transform: uppercase;
  letter-spacing: 0.08em;
}
.ct-stage-title {
  font-size: 0.96rem;
  font-weight: 700;
  color: var(--ct-ink);
  margin: 0.2rem 0 0.45rem 0;
}
.ct-stage-metric {
  font-family: var(--ct-font-mono);
  font-size: 0.80rem;
  color: var(--ct-ink-2);
  margin-top: 0.5rem;
  line-height: 1.4;
}

/* Callouts & Disclaimers */
.ct-callout {
  border-radius: var(--ct-radius-sm);
  padding: 0.85rem 1rem;
  font-size: 0.86rem;
  line-height: 1.48;
  border: 1px solid var(--ct-border);
  background: var(--ct-surface);
  margin-bottom: 0.85rem;
  overflow-wrap: break-word;
  word-break: break-word;
  max-width: 100%;
  box-sizing: border-box;
}
.ct-callout-teal {
  background: #EDF7F6;
  border-color: #B6DDD9;
  color: #0F3E3D;
}
.ct-callout-amber {
  background: #FFFBEB;
  border-color: #FCD34D;
  color: #78350F;
}
.ct-callout-red {
  background: #FEF2F2;
  border-color: #FCA5A5;
  color: #7F1D1D;
}
.ct-callout-navy {
  background: #F1F5F9;
  border-color: #CBD5E1;
  color: #1E293B;
}

/* Monospace Hash Block */
.ct-hash-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.65rem 1rem;
  padding: 0.58rem 0;
  border-bottom: 1px solid #EEF1F5;
  flex-wrap: wrap;
  min-width: 0;
}
.ct-hash-row:last-child { border-bottom: none; }
.ct-hash-key {
  font-size: 0.81rem;
  font-weight: 600;
  color: var(--ct-ink-2);
  overflow-wrap: break-word;
}
.ct-hash-val {
  font-family: var(--ct-font-mono);
  font-size: 0.76rem;
  color: var(--ct-ink);
  word-break: break-all;
  overflow-wrap: anywhere;
}

/* Clean Editorial Table */
.ct-table-wrap {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius);
  overflow-x: auto;
  margin-bottom: 0.9rem;
  box-shadow: var(--ct-shadow-sm);
  max-width: 100%;
  box-sizing: border-box;
}
table.ct-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.83rem;
}
table.ct-table th {
  text-align: left;
  padding: 0.68rem 0.9rem;
  font-size: 0.69rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--ct-muted);
  background: #F8FAFC;
  border-bottom: 1px solid var(--ct-border);
  white-space: nowrap;
}
table.ct-table td {
  padding: 0.64rem 0.9rem;
  border-bottom: 1px solid #F1F5F9;
  color: var(--ct-ink);
  vertical-align: middle;
  overflow-wrap: break-word;
}
table.ct-table tr:last-child td { border-bottom: none; }
table.ct-table tr:hover td { background: #FAFBFB; }
.ct-num {
  font-family: var(--ct-font-mono);
  font-variant-numeric: tabular-nums;
  text-align: right !important;
}
.ct-mono {
  font-family: var(--ct-font-mono);
  font-size: 0.79rem;
}

/* Verification Chain Motif (Hero & Pipeline storytelling) */
.ct-chain {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.55rem 0.4rem;
  margin-top: 1.2rem;
  padding: 0.72rem 0.95rem;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(148, 163, 184, 0.18);
  border-radius: var(--ct-radius-sm);
  max-width: 100%;
  box-sizing: border-box;
}
.ct-chain-node {
  display: flex;
  align-items: center;
  gap: 0.48rem;
  min-width: 0;
  flex: 0 1 auto;
}
.ct-chain-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex-shrink: 0;
  box-shadow: 0 0 0 3px rgba(255, 255, 255, 0.08);
}
.ct-chain-dot-ok { background: #2DD4BF; box-shadow: 0 0 0 3px rgba(45, 212, 191, 0.22); }
.ct-chain-dot-warn { background: #F59E0B; box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.22); }
.ct-chain-dot-fail { background: #F87171; box-shadow: 0 0 0 3px rgba(248, 113, 113, 0.24); }
.ct-chain-dot-na { background: #64748B; box-shadow: 0 0 0 3px rgba(100, 116, 139, 0.22); }
.ct-chain-text {
  display: flex;
  flex-direction: column;
  line-height: 1.15;
}
.ct-chain-name {
  font-family: var(--ct-font-mono);
  font-size: 0.70rem;
  font-weight: 600;
  letter-spacing: 0.06em;
  color: #F1F5F9;
  text-transform: uppercase;
}
.ct-chain-sub {
  font-size: 0.67rem;
  color: #94A3B8;
  margin-top: 2px;
}
.ct-chain-link {
  flex: 1;
  min-width: 24px;
  height: 1px;
  margin: 0 0.75rem;
  background: linear-gradient(90deg, rgba(45, 212, 191, 0.55), rgba(148, 163, 184, 0.35));
}
.ct-chain-link-na {
  background: rgba(148, 163, 184, 0.25);
}
@media (max-width: 900px) {
  .ct-chain { gap: 0.65rem 1.1rem; }
  .ct-chain-link { display: none; }
}

/* Proof Certificate Research Card — container-responsive, zero clipping */
.ct-proof-card {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-top: 3px solid var(--ct-teal);
  border-radius: var(--ct-radius);
  padding: 0;
  box-shadow: var(--ct-shadow-sm);
  margin-bottom: 1rem;
  width: 100%;
  max-width: 100%;
  min-width: 0;
  box-sizing: border-box;
  container-type: inline-size;
}
.ct-proof-card-warn { border-top-color: var(--ct-amber); }
.ct-proof-card-slate { border-top-color: #64748B; }
.ct-proof-grid {
  display: grid;
  grid-template-columns: minmax(136px, 165px) minmax(0, 1fr);
  width: 100%;
  min-width: 0;
}
.ct-proof-left {
  background: #F8FAFC;
  border-right: 1px solid var(--ct-border);
  padding: 1.15rem 1.05rem;
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: flex-start;
  gap: 0.45rem;
  min-width: 0;
  box-sizing: border-box;
}
.ct-proof-right {
  padding: 1.15rem 1.25rem;
  min-width: 0;
  max-width: 100%;
  overflow-wrap: anywhere;
  word-break: break-word;
  box-sizing: border-box;
}
@container (max-width: 580px) {
  .ct-proof-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .ct-proof-left {
    border-right: none;
    border-bottom: 1px solid var(--ct-border);
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    padding: 0.9rem 1.15rem;
  }
}
@media (max-width: 1080px) {
  .ct-proof-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .ct-proof-left {
    border-right: none;
    border-bottom: 1px solid var(--ct-border);
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    padding: 0.9rem 1.15rem;
  }
}
.ct-proof-caption {
  font-family: var(--ct-font-mono);
  font-size: 0.66rem;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--ct-muted);
}
.ct-proof-foot {
  border-top: 1px solid #EEF1F5;
  background: #FAFBFC;
  padding: 0.65rem 1.25rem;
  font-size: 0.77rem;
  color: var(--ct-muted);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.65rem;
  flex-wrap: wrap;
  line-height: 1.4;
  min-width: 0;
  overflow-wrap: break-word;
  border-bottom-left-radius: var(--ct-radius);
  border-bottom-right-radius: var(--ct-radius);
}

/* KPI refinement */
.ct-kpi-top {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 0.45rem;
  gap: 0.4rem;
}
.ct-kpi-idx {
  font-family: var(--ct-font-mono);
  font-size: 0.66rem;
  color: #94A3B8;
  letter-spacing: 0.06em;
  flex-shrink: 0;
}

/* Research Result Spotlight */
.ct-research-box {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-left: 4px solid var(--ct-teal);
  border-radius: var(--ct-radius);
  padding: 1.25rem 1.4rem;
  margin-bottom: 1rem;
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
  overflow-wrap: break-word;
}
.ct-research-q {
  font-size: 0.98rem;
  font-weight: 600;
  color: var(--ct-ink);
  line-height: 1.48;
  margin: 0.35rem 0 0.85rem 0;
  overflow-wrap: break-word;
  word-break: break-word;
}
.ct-research-num {
  font-family: var(--ct-font-mono);
  font-size: clamp(2rem, 3vw, 2.5rem);
  font-weight: 700;
  color: var(--ct-navy);
  line-height: 1;
  font-variant-numeric: tabular-nums;
}

/* Streamlit Tabs polish */
.stTabs [data-baseweb="tab-list"] {
  gap: 0.35rem;
  border-bottom: 1px solid var(--ct-border);
  margin-bottom: 0.85rem;
}
.stTabs [data-baseweb="tab"] {
  font-family: var(--ct-font-sans);
  font-size: 0.85rem;
  font-weight: 600;
  color: var(--ct-muted);
  padding: 0.5rem 0.9rem;
}
.stTabs [aria-selected="true"] {
  color: var(--ct-teal) !important;
  border-bottom: 2px solid var(--ct-teal) !important;
}

/* Main primary buttons */
.stButton > button[kind="primary"] {
  background-color: var(--ct-navy);
  color: #FFFFFF;
  border: 1px solid var(--ct-navy);
  border-radius: 6px;
  font-weight: 600;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}
.stButton > button[kind="primary"]:hover:not(:disabled) {
  background-color: var(--ct-teal);
  border-color: var(--ct-teal);
}

/* Synthetic Demo Panel — visually distinct from reference dataset */
.ct-demo-card {
  background: var(--ct-surface);
  border: 1px solid #CBD5E1;
  border-top: 3px solid var(--ct-navy);
  border-radius: 8px;
  padding: 1.15rem 1.35rem;
  margin-bottom: 0.75rem;
  box-shadow: 0 2px 8px rgba(11, 18, 32, 0.045);
}
.ct-demo-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
  margin-bottom: 0.45rem;
}
.ct-demo-title {
  font-size: 1.02rem;
  font-weight: 700;
  color: var(--ct-navy);
  letter-spacing: -0.015em;
}
.ct-demo-desc {
  font-size: 0.85rem;
  color: var(--ct-ink-2);
  line-height: 1.48;
  margin: 0 0 0.55rem 0;
}
.ct-demo-result {
  background: #F8FAFC;
  border: 1px solid var(--ct-border);
  border-left: 4px solid var(--ct-navy);
  border-radius: 7px;
  padding: 1.05rem 1.2rem;
  margin-top: 0.65rem;
  margin-bottom: 0.9rem;
}
.ct-demo-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0.65rem;
  margin-top: 0.75rem;
}
@media (max-width: 960px) {
  .ct-demo-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 560px) {
  .ct-demo-grid { grid-template-columns: 1fr; }
}
.ct-demo-metric {
  background: #FFFFFF;
  border: 1px solid var(--ct-border);
  border-radius: 6px;
  padding: 0.65rem 0.8rem;
}
.ct-demo-metric-lbl {
  font-size: 0.69rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--ct-muted);
  font-weight: 600;
}
.ct-demo-metric-val {
  font-family: var(--ct-font-mono);
  font-size: 1.18rem;
  font-weight: 600;
  color: var(--ct-navy);
  margin-top: 0.2rem;
  font-variant-numeric: tabular-nums;
}
.ct-demo-metric-sub {
  font-size: 0.72rem;
  color: var(--ct-muted);
  margin-top: 0.15rem;
}

/* Static Architecture Overview Diagram */
.ct-arch-wrap {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: 8px;
  padding: 1.05rem 1.2rem 0.9rem 1.2rem;
  margin-bottom: 1rem;
}
.ct-arch-note {
  font-family: var(--ct-font-mono);
  font-size: 0.69rem;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--ct-muted);
  margin-bottom: 0.75rem;
}
.ct-arch-flow {
  display: flex;
  align-items: stretch;
  gap: 0.45rem;
  overflow-x: auto;
  padding-bottom: 0.2rem;
}
.ct-arch-step {
  flex: 1 0 132px;
  background: #F8FAFC;
  border: 1px solid var(--ct-border);
  border-top: 2px solid var(--ct-navy);
  border-radius: 6px;
  padding: 0.7rem 0.75rem;
}
.ct-arch-step-teal { border-top-color: var(--ct-teal); }
.ct-arch-step-num {
  font-family: var(--ct-font-mono);
  font-size: 0.66rem;
  color: var(--ct-teal);
  font-weight: 600;
}
.ct-arch-step-name {
  font-size: 0.84rem;
  font-weight: 700;
  color: var(--ct-ink);
  margin: 0.18rem 0 0.22rem 0;
}
.ct-arch-step-sub {
  font-size: 0.72rem;
  color: var(--ct-muted);
  line-height: 1.32;
}
.ct-arch-arrow {
  display: flex;
  align-items: center;
  justify-content: center;
  color: #64748B;
  font-family: var(--ct-font-mono);
  font-size: 0.95rem;
  font-weight: 600;
  flex-shrink: 0;
  padding: 0 0.05rem;
}

/* Status freshness line */
.ct-fresh-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
  font-size: 0.76rem;
  color: var(--ct-muted);
  margin: -0.45rem 0 0.85rem 0;
}

/* Gentle entrance for tables, proof cards, demo panel, and Plotly charts */
div[data-testid="stPlotlyChart"] {
  background: var(--ct-surface);
  border: 1px solid var(--ct-border);
  border-radius: var(--ct-radius);
  padding: 0.4rem 0.55rem 0.15rem 0.55rem;
  box-shadow: var(--ct-shadow-sm);
  animation: ctRiseIn 400ms var(--ct-ease) both;
  transition: border-color 200ms var(--ct-ease), box-shadow 200ms var(--ct-ease);
}
div[data-testid="stPlotlyChart"]:hover {
  border-color: var(--ct-border-strong);
  box-shadow: var(--ct-shadow-md);
}
.ct-table-wrap,
.ct-proof-card,
.ct-research-box,
.ct-demo-card,
.ct-demo-result,
.ct-arch-wrap {
  animation: ctRiseIn 400ms var(--ct-ease) both;
}

.ct-proof-card,
.ct-demo-card,
.ct-research-box {
  transition: border-color 200ms var(--ct-ease), box-shadow 200ms var(--ct-ease);
}
.ct-proof-card:hover,
.ct-demo-card:hover,
.ct-research-box:hover {
  border-color: var(--ct-border-strong);
  box-shadow: var(--ct-shadow-md);
}

/* Accessibility: honor user reduced-motion preference */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
  .ct-card-kpi:hover,
  .ct-stage:hover,
  section[data-testid="stSidebar"] .stButton > button:active {
    transform: none !important;
  }
}
</style>
"""


def esc(value: Any) -> str:
    """HTML-escape any dynamic value before rendering inside HTML templates."""
    return html.escape("" if value is None else str(value), quote=True)


def badge_html(label: str, tone: str = "slate") -> str:
    """Return an escaped status badge span."""
    safe_tone = tone if tone in {"teal", "teal-dark", "amber", "red", "slate", "navy-ghost"} else "slate"
    return f'<span class="ct-badge ct-badge-{safe_tone}">{esc(label)}</span>'


def status_tone(status: str | None) -> str:
    """Map pipeline/API status strings to restrained semantic tones."""
    val = (status or "").upper()
    if val in {"SUCCESS", "OK", "PASSED", "TRUE", "VERIFIED"}:
        return "teal"
    if val in {"PARTIAL", "SUPPRESSED", "WARNING", "INVALID_PARAMS"}:
        return "amber"
    if val in {"FAILED", "MALFORMED", "ERROR", "INVALID"}:
        return "red"
    return "slate"


def kpi_card_html(
    label: str,
    value: str,
    sub: str = "",
    accent: str = "teal",
    index: str = "",
) -> str:
    safe_accent = accent if accent in {"teal", "amber", "red", "navy"} else "teal"
    idx_html = f'<span class="ct-kpi-idx">{esc(index)}</span>' if index else ""
    return (
        f'<div class="ct-card ct-card-kpi ct-card-accent-{safe_accent}">'
        f'<div class="ct-kpi-top"><div class="ct-kpi-label" style="margin-bottom:0;">{esc(label)}</div>{idx_html}</div>'
        f'<div class="ct-kpi-value">{esc(value)}</div>'
        f'<div class="ct-kpi-sub">{esc(sub)}</div>'
        f"</div>"
    )


def verification_chain_html(nodes: list[tuple[str, str, str]]) -> str:
    """Render the signature CohortProof traceability rail.

    nodes: [(stage_name, short_sublabel, tone)] where tone in {"ok","warn","fail","na"}.
    """
    parts: list[str] = []
    for idx, (name, sub, tone) in enumerate(nodes):
        safe_tone = tone if tone in {"ok", "warn", "fail", "na"} else "na"
        if idx > 0:
            prev_tone = nodes[idx - 1][2]
            link_cls = "ct-chain-link" if prev_tone == "ok" else "ct-chain-link ct-chain-link-na"
            parts.append(f'<div class="{link_cls}"></div>')
        parts.append(
            '<div class="ct-chain-node">'
            f'<span class="ct-chain-dot ct-chain-dot-{safe_tone}"></span>'
            '<div class="ct-chain-text">'
            f'<span class="ct-chain-name">{esc(name)}</span>'
            f'<span class="ct-chain-sub">{esc(sub)}</span>'
            "</div>"
            "</div>"
        )
    return f'<div class="ct-chain">{"".join(parts)}</div>'


def fingerprint_copy_component_html(rows: list[tuple[str, str | None]]) -> str:
    """Build a self-contained HTML/JS card with full SHA-256 digests and Copy buttons.

    All displayed text is HTML-escaped and values are transferred via `data-copy`
    attributes (zero inline JS string interpolation). Provides clear Copied /
    Copy failed feedback with a safe textarea fallback.
    """
    row_html_parts: list[str] = []
    for label, digest in rows:
        has_value = isinstance(digest, str) and digest.strip() != ""
        if has_value:
            btn_html = (
                f'<button type="button" class="fp-btn" data-copy="{esc(digest)}" '
                f'aria-label="Copy {esc(label)}">Copy</button>'
                '<span class="fp-status" aria-live="polite"></span>'
            )
            val_html = f'<span class="fp-val">{esc(digest)}</span>'
        else:
            btn_html = '<span class="fp-na">Unavailable</span>'
            val_html = '<span class="fp-val fp-val-na">— (not supplied)</span>'
        row_html_parts.append(
            '<div class="fp-row">'
            f'<div class="fp-key">{esc(label)}</div>'
            f'<div class="fp-val-wrap">{val_html}</div>'
            f'<div class="fp-action">{btn_html}</div>'
            "</div>"
        )

    return (
        "<!doctype html><html><head><meta charset='utf-8'><style>"
        "*{box-sizing:border-box;margin:0;padding:0;}"
        "body{font-family:'IBM Plex Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
        "background:transparent;color:#0F172A;}"
        ".fp-card{background:#FFFFFF;border:1px solid #E4E8EF;border-radius:8px;"
        "padding:0.25rem 1.05rem;box-shadow:0 1px 2px rgba(11,18,32,0.03),0 1px 3px rgba(11,18,32,0.04);}"
        ".fp-row{display:flex;align-items:center;justify-content:space-between;gap:0.85rem;"
        "padding:0.62rem 0;border-bottom:1px solid #EEF1F5;flex-wrap:wrap;}"
        ".fp-row:last-child{border-bottom:none;}"
        ".fp-key{font-size:0.79rem;font-weight:600;color:#334155;min-width:190px;}"
        ".fp-val-wrap{flex:1;min-width:220px;}"
        ".fp-val{font-family:'IBM Plex Mono','SFMono-Regular',Menlo,monospace;font-size:0.75rem;"
        "color:#0F172A;word-break:break-all;}"
        ".fp-val-na{color:#64748B;}"
        ".fp-action{display:flex;align-items:center;gap:0.45rem;flex-shrink:0;}"
        ".fp-btn{font-family:'IBM Plex Sans',sans-serif;font-size:0.73rem;font-weight:600;"
        "padding:0.26rem 0.65rem;border-radius:4px;border:1px solid #CBD5E1;"
        "background:#F8FAFC;color:#0F172A;cursor:pointer;transition:all 0.14s ease;}"
        ".fp-btn:hover{border-color:#0D7C7B;color:#0D7C7B;background:#E6F4F3;}"
        ".fp-btn.ok{border-color:#0D7C7B;background:#0D7C7B;color:#FFFFFF;}"
        ".fp-btn.err{border-color:#B45309;background:#FEF3C7;color:#92400E;}"
        ".fp-status{font-family:'IBM Plex Mono',monospace;font-size:0.69rem;color:#085453;min-width:58px;}"
        ".fp-status.err{color:#92400E;}"
        ".fp-na{font-size:0.71rem;color:#94A3B8;font-family:'IBM Plex Mono',monospace;}"
        "</style></head><body>"
        f'<div class="fp-card">{"".join(row_html_parts)}</div>'
        "<script>"
        "function fallbackCopy(text){"
        "try{var ta=document.createElement('textarea');ta.value=text;"
        "ta.style.position='fixed';ta.style.opacity='0';document.body.appendChild(ta);"
        "ta.focus();ta.select();var ok=document.execCommand('copy');document.body.removeChild(ta);"
        "return !!ok;}catch(e){return false;}}"
        "document.querySelectorAll('.fp-btn').forEach(function(btn){"
        "btn.addEventListener('click',function(){"
        "var text=btn.getAttribute('data-copy')||'';"
        "var st=btn.nextElementSibling;"
        "function done(ok){"
        "btn.classList.remove('ok','err');"
        "if(st){st.classList.remove('err');}"
        "if(ok){btn.classList.add('ok');btn.textContent='Copied';"
        "if(st){st.textContent='Copied';}}"
        "else{btn.classList.add('err');btn.textContent='Retry';"
        "if(st){st.classList.add('err');st.textContent='Failed';}}"
        "setTimeout(function(){btn.classList.remove('ok','err');btn.textContent='Copy';"
        "if(st){st.classList.remove('err');st.textContent='';}},2200);"
        "}"
        "if(navigator.clipboard&&window.isSecureContext){"
        "navigator.clipboard.writeText(text).then(function(){done(true);}).catch(function(){done(fallbackCopy(text));});"
        "}else{done(fallbackCopy(text));}"
        "});});"
        "</script></body></html>"
    )


def page_header_html(kicker: str, title: str, description: str) -> str:
    return (
        '<div class="ct-page-head">'
        f'<div class="ct-page-kicker">{esc(kicker)}</div>'
        f'<h1 class="ct-page-title">{esc(title)}</h1>'
        f'<p class="ct-page-desc">{esc(description)}</p>'
        "</div>"
    )


def callout_html(title: str, body: str, tone: str = "navy") -> str:
    safe_tone = tone if tone in {"teal", "amber", "red", "navy"} else "navy"
    return (
        f'<div class="ct-callout ct-callout-{safe_tone}">'
        f"<strong>{esc(title)}</strong> — {esc(body)}"
        "</div>"
    )


def static_architecture_diagram_html() -> str:
    """Render an explicitly labeled static architecture diagram (not live telemetry)."""
    steps = [
        ("01", "Source CSVs", "4 clinical tables (patients, conditions, meds, labs)", False),
        ("02", "Ingestion", "Schema validation, FK checks, exact dedup", False),
        ("03", "Normalization", "Calendar dates, RxNorm generics, unit safety", False),
        ("04", "Privacy Engine", "HMAC-SHA256 tokens, ID & free-text removal", True),
        ("05", "Research Query", "Parameterized SQL + Python cross-check", True),
        ("06", "Provenance Ledger", "SHA-256 digests & table reconciliation", True),
    ]
    nodes: list[str] = []
    for idx, (num, name, desc, teal) in enumerate(steps):
        if idx > 0:
            nodes.append('<div class="ct-arch-arrow" aria-hidden="true">→</div>')
        cls = "ct-arch-step ct-arch-step-teal" if teal else "ct-arch-step"
        nodes.append(
            f'<div class="{cls}">'
            f'<div class="ct-arch-step-num">{esc(num)}</div>'
            f'<div class="ct-arch-step-name">{esc(name)}</div>'
            f'<div class="ct-arch-step-sub">{esc(desc)}</div>'
            "</div>"
        )
    return (
        '<div class="ct-arch-wrap">'
        '<div class="ct-arch-note">Architecture overview — static diagram, not live telemetry</div>'
        f'<div class="ct-arch-flow">{"".join(nodes)}</div>'
        "</div>"
    )


def render_table_html(
    headers: list[tuple[str, str]],
    rows: list[list[tuple[str, str, bool]]],
) -> str:
    """Render an escaped, clean editorial HTML table.

    headers: [(label, css_class)]
    rows: list of rows, each cell is (text_or_html, css_class, is_trusted_html)
    """
    thead = "".join(
        f'<th class="{esc(cls)}">{esc(lbl)}</th>' for lbl, cls in headers
    )
    body_rows = []
    for row in rows:
        cells = []
        for content, cls, trusted in row:
            inner = content if trusted else esc(content)
            cells.append(f'<td class="{esc(cls)}">{inner}</td>')
        body_rows.append(f"<tr>{''.join(cells)}</tr>")
    return (
        '<div class="ct-table-wrap"><table class="ct-table">'
        f"<thead><tr>{thead}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )
