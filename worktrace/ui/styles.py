"""Modern light stylesheet for WorkTrace."""

APP_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #F8FAFC;
    color: #0F172A;
    font-family: "Noto Sans CJK SC", "Ubuntu", "Microsoft YaHei", sans-serif;
    font-size: 13px;
}

QFrame#Sidebar {
    background-color: #FFFFFF;
    border-right: 1px solid #E2E8F0;
}

QLabel#BrandTitle {
    font-size: 17px;
    font-weight: 700;
    color: #1E293B;
}

QLabel#BrandSub {
    font-size: 11px;
    color: #64748B;
}

QPushButton#NavButton {
    text-align: left;
    padding: 10px 14px;
    border: none;
    border-radius: 8px;
    background-color: transparent;
    color: #475569;
    font-size: 13px;
    font-weight: 500;
}
QPushButton#NavButton:hover {
    background-color: #F1F5F9;
    color: #0F172A;
}
QPushButton#NavButton[active="true"] {
    background-color: #EEF2FF;
    color: #4338CA;
    font-weight: 700;
}

QFrame#Card {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
}

QFrame#BannerCard {
    background-color: #FFFFFF;
    border: 1px solid #C7D2FE;
    border-radius: 10px;
}

QLabel#SectionTitle {
    font-size: 15px;
    font-weight: 700;
    color: #0F172A;
}

QLabel#StatLabel {
    font-size: 12px;
    color: #64748B;
}

QLabel#StatValue {
    font-size: 20px;
    font-weight: 700;
    color: #1E293B;
}

QLabel#StatusPill {
    padding: 4px 10px;
    border-radius: 12px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#StatusPill[state="recording"] {
    background-color: #DCFCE7;
    color: #166534;
}
QLabel#StatusPill[state="paused"] {
    background-color: #FEF3C7;
    color: #92400E;
}
QLabel#StatusPill[state="idle"] {
    background-color: #E2E8F0;
    color: #475569;
}

QPushButton {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 6px 14px;
    color: #1E293B;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #F1F5F9;
    border-color: #94A3B8;
}
QPushButton:pressed {
    background-color: #E2E8F0;
}
QPushButton:disabled {
    background-color: #F1F5F9;
    color: #94A3B8;
    border-color: #E2E8F0;
}

QPushButton#PrimaryButton {
    background-color: #4F46E5;
    border: 1px solid #4F46E5;
    color: #FFFFFF;
    font-weight: 600;
}
QPushButton#PrimaryButton:hover {
    background-color: #4338CA;
    border-color: #4338CA;
}
QPushButton#PrimaryButton:disabled {
    background-color: #A5B4FC;
    border-color: #A5B4FC;
}

QPushButton#DangerButton {
    background-color: #FEF2F2;
    border: 1px solid #FECACA;
    color: #B91C1C;
}
QPushButton#DangerButton:hover {
    background-color: #FEE2E2;
}

QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QDateEdit {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 6px 9px;
    color: #0F172A;
    selection-background-color: #C7D2FE;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDateEdit:focus {
    border: 1px solid #4F46E5;
}

QTableWidget {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    gridline-color: #F1F5F9;
    alternate-background-color: #F8FAFC;
}
QHeaderView::section {
    background-color: #F8FAFC;
    color: #475569;
    font-weight: 600;
    padding: 7px 8px;
    border: none;
    border-bottom: 1px solid #E2E8F0;
}
QTableWidget::item {
    padding: 5px 8px;
}
QTableWidget::item:selected {
    background-color: #EEF2FF;
    color: #1E293B;
}

QListWidget {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 4px;
}
QListWidget::item {
    padding: 8px 10px;
    border-radius: 6px;
}
QListWidget::item:selected {
    background-color: #EEF2FF;
    color: #3730A3;
    font-weight: 600;
}
QListWidget::item:hover {
    background-color: #F1F5F9;
}

QGroupBox {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 10px;
    margin-top: 12px;
    padding: 14px 12px 12px 12px;
    font-weight: 700;
    color: #1E293B;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    background-color: #FFFFFF;
}

QScrollArea {
    border: none;
    background-color: transparent;
}
"""
