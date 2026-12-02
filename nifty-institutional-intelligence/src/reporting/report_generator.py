from fpdf import FPDF
import pandas as pd
import os

class PDFReportGenerator:
    def __init__(self, title, data_frame):
        self.title = title
        self.data_frame = data_frame
        self.pdf = FPDF()
        self.pdf.set_auto_page_break(auto=True, margin=15)
        self.pdf.add_page()

    def header(self):
        self.pdf.set_font('Arial', 'B', 12)
        self.pdf.cell(0, 10, self.title, 0, 1, 'C')

    def footer(self):
        self.pdf.set_y(-15)
        self.pdf.set_font('Arial', 'I', 8)
        self.pdf.cell(0, 10, f'Page {self.pdf.page_no()}', 0, 0, 'C')

    def add_table(self):
        self.pdf.set_font('Arial', '', 10)
        for i in range(len(self.data_frame)):
            for j in range(len(self.data_frame.columns)):
                self.pdf.cell(40, 10, str(self.data_frame.iat[i, j]), 1)
            self.pdf.ln()

    def generate_report(self, output_path):
        self.header()
        self.add_table()
        self.footer()
        self.pdf.output(output_path)

class ExcelReportGenerator:
    def __init__(self, title, data_frame):
        self.title = title
        self.data_frame = data_frame

    def generate_report(self, output_path):
        with pd.ExcelWriter(output_path, engine='xlsxwriter') as writer:
            self.data_frame.to_excel(writer, sheet_name='Summary', index=False)
            workbook = writer.book
            worksheet = writer.sheets['Summary']
            worksheet.write('A1', self.title)

def generate_reports(data_frame, output_dir):
    pdf_report = PDFReportGenerator("Nifty Futures & Options Report", data_frame)
    pdf_report.generate_report(os.path.join(output_dir, 'nifty_report.pdf'))

    excel_report = ExcelReportGenerator("Nifty Futures & Options Report", data_frame)
    excel_report.generate_report(os.path.join(output_dir, 'nifty_report.xlsx'))