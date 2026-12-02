import pytest
from src.reporting.report_generator import generate_report

def test_generate_report():
    # Sample data for testing
    sample_data = {
        'title': 'Nifty Futures & Options Report',
        'summary': 'This is a summary of the report.',
        'data': [
            {'option': 'NIFTY21JUL15000CE', 'price': 200, 'volume': 1500},
            {'option': 'NIFTY21JUL15000PE', 'price': 180, 'volume': 1200},
        ]
    }
    
    # Generate report
    report = generate_report(sample_data)
    
    # Check if report is generated correctly
    assert report is not None
    assert 'Nifty Futures & Options Report' in report
    assert 'This is a summary of the report.' in report
    assert len(report['data']) == 2

def test_report_format():
    sample_data = {
        'title': 'Nifty Futures & Options Report',
        'summary': 'This is a summary of the report.',
        'data': []
    }
    
    report = generate_report(sample_data)
    
    # Check if the report format is correct
    assert isinstance(report, dict)
    assert 'title' in report
    assert 'summary' in report
    assert 'data' in report

def test_empty_report():
    sample_data = {
        'title': 'Empty Report',
        'summary': 'No data available.',
        'data': []
    }
    
    report = generate_report(sample_data)
    
    # Check if the report handles empty data correctly
    assert report['data'] == []