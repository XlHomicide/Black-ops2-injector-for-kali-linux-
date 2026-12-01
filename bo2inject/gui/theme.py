COLORS = {
    "bg": "#0f1115",
    "panel": "#171a21",
    "card": "#1c2029",
    "border": "#2a2f3a",
    "text": "#e6e8ee",
    "muted": "#8a93a6",
    "accent": "#f59e0b",
    "ok": "#22c55e",
    "warn": "#f59e0b",
    "bad": "#ef4444",
    "idle": "#4b5563",
}

STYLESHEET = f"""
QWidget {{ background: {COLORS['bg']}; color: {COLORS['text']}; }}
QLabel#header {{ font-size: 16px; font-weight: 700; letter-spacing: 2px; color: {COLORS['accent']}; }}
QLabel#muted, QLabel#cardDetail {{ color: {COLORS['muted']}; }}
QLabel#cardTitle {{ color: {COLORS['muted']}; font-size: 10px; font-weight: 700; letter-spacing: 1px; }}
QLabel#cardValue {{ font-size: 14px; font-weight: 600; }}
QLabel#verdict {{ font-size: 13px; }}
QFrame#card {{ background: {COLORS['card']}; border: 1px solid {COLORS['border']}; border-radius: 8px; }}
QFrame#card QLabel {{ background: transparent; }}
QGroupBox {{ background: {COLORS['panel']}; border: 1px solid {COLORS['border']}; border-radius: 8px;
            margin-top: 14px; padding: 10px; font-weight: 600; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; color: {COLORS['muted']}; }}
QGroupBox QLabel, QGroupBox QCheckBox {{ background: transparent; }}
QLineEdit, QComboBox, QPlainTextEdit, QTableWidget {{
    background: #0b0d11; border: 1px solid {COLORS['border']}; border-radius: 6px; padding: 5px;
    selection-background-color: {COLORS['accent']}; selection-color: #000; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {COLORS['accent']}; }}
QPlainTextEdit#mono {{ font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace; font-size: 9pt; }}
QPushButton {{ background: #262b36; border: 1px solid {COLORS['border']}; border-radius: 6px; padding: 7px 14px; }}
QPushButton:hover {{ background: #303644; }}
QPushButton:disabled {{ color: #5b6372; background: #1a1d24; }}
QPushButton#primary {{ background: {COLORS['accent']}; color: #111; border: none; font-weight: 700; }}
QPushButton#primary:hover {{ background: #fbbf24; }}
QPushButton#primary:disabled {{ background: #4a3a17; color: #8a7a55; }}
QPushButton#danger {{ background: #3a1517; border-color: #5c1d21; color: #fca5a5; }}
QPushButton#danger:disabled {{ background: #1a1d24; color: #5b6372; border-color: {COLORS['border']}; }}
QProgressBar {{ background: #0b0d11; border: 1px solid {COLORS['border']}; border-radius: 6px; height: 20px;
               text-align: center; color: {COLORS['text']}; }}
QProgressBar::chunk {{ background: {COLORS['accent']}; border-radius: 5px; }}
QTabWidget::pane {{ border: 1px solid {COLORS['border']}; border-radius: 6px; }}
QTabBar::tab {{ background: {COLORS['panel']}; padding: 6px 14px; border-top-left-radius: 6px;
               border-top-right-radius: 6px; margin-right: 2px; color: {COLORS['muted']}; }}
QTabBar::tab:selected {{ color: {COLORS['text']}; background: #232836; }}
QHeaderView::section {{ background: {COLORS['panel']}; color: {COLORS['muted']}; border: none; padding: 5px; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid #5b6372; border-radius: 3px; background: #0b0d11; }}
QCheckBox::indicator:checked {{ background: {COLORS['accent']}; border-color: {COLORS['accent']}; }}
QCheckBox::indicator:hover {{ border-color: {COLORS['accent']}; }}
QSplitter::handle {{ background: {COLORS['bg']}; }}
QToolTip {{ background: {COLORS['card']}; color: {COLORS['text']}; border: 1px solid {COLORS['border']}; }}
"""
