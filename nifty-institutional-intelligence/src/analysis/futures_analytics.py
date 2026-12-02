def analyze_futures_data(futures_data):
    """
    Analyze futures data to detect build-up and institutional positioning.

    Parameters:
    futures_data (DataFrame): A pandas DataFrame containing futures data.

    Returns:
    dict: A dictionary containing analysis results.
    """
    analysis_results = {}

    # Example analysis: Calculate open interest change
    futures_data['OI_Change'] = futures_data['Open_Interest'].diff()
    analysis_results['OI_Change'] = futures_data[['Date', 'OI_Change']]

    # Example analysis: Detect build-up
    build_up = futures_data[futures_data['OI_Change'] > 0]
    analysis_results['Build_Up'] = build_up[['Date', 'OI_Change']]

    # Example analysis: Institutional positioning
    institutional_positioning = futures_data[futures_data['Institutional_Buy_Sell'] > 0]
    analysis_results['Institutional_Positioning'] = institutional_positioning[['Date', 'Institutional_Buy_Sell']]

    return analysis_results

def generate_futures_report(analysis_results):
    """
    Generate a report based on the futures analysis results.

    Parameters:
    analysis_results (dict): A dictionary containing analysis results.

    Returns:
    str: A summary report as a string.
    """
    report = "Futures Analysis Report\n"
    report += "=" * 30 + "\n\n"

    report += "Open Interest Change:\n"
    report += analysis_results['OI_Change'].to_string(index=False) + "\n\n"

    report += "Detected Build-Up:\n"
    report += analysis_results['Build_Up'].to_string(index=False) + "\n\n"

    report += "Institutional Positioning:\n"
    report += analysis_results['Institutional_Positioning'].to_string(index=False) + "\n"

    return report