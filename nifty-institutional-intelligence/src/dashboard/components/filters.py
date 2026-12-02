from typing import List
import streamlit as st

def filter_by_date(data: List[dict], start_date: str, end_date: str) -> List[dict]:
    """Filter data by date range."""
    return [entry for entry in data if start_date <= entry['date'] <= end_date]

def filter_by_option_type(data: List[dict], option_type: str) -> List[dict]:
    """Filter data by option type (e.g., 'call' or 'put')."""
    return [entry for entry in data if entry['option_type'] == option_type]

def filter_by_strike_price(data: List[dict], min_strike: float, max_strike: float) -> List[dict]:
    """Filter data by strike price range."""
    return [entry for entry in data if min_strike <= entry['strike_price'] <= max_strike]

def display_filters(data: List[dict]) -> List[dict]:
    """Display filter options in the Streamlit dashboard."""
    st.sidebar.header("Filter Options")
    
    start_date = st.sidebar.date_input("Start Date")
    end_date = st.sidebar.date_input("End Date")
    option_type = st.sidebar.selectbox("Option Type", ["All", "Call", "Put"])
    min_strike = st.sidebar.number_input("Minimum Strike Price", min_value=0.0)
    max_strike = st.sidebar.number_input("Maximum Strike Price", min_value=0.0)

    filtered_data = data

    if start_date and end_date:
        filtered_data = filter_by_date(filtered_data, str(start_date), str(end_date))
    
    if option_type != "All":
        filtered_data = filter_by_option_type(filtered_data, option_type.lower())
    
    filtered_data = filter_by_strike_price(filtered_data, min_strike, max_strike)

    return filtered_data