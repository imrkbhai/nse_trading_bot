import requests
import pandas as pd
from datetime import datetime, timedelta

def download_nse_data(symbol, start_date, end_date):
    url = f"https://www.nseindia.com/api/option-chain-indices?symbol={symbol}"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }
    response = requests.get(url, headers=headers)
    if response.status_code == 200:
        return response.json()
    else:
        raise Exception(f"Failed to fetch data: {response.status_code}")

def fetch_historical_data(symbol):
    end_date = datetime.now()
    start_date = end_date - timedelta(days=30)  # Fetch last 30 days of data
    data = download_nse_data(symbol, start_date.strftime('%Y-%m-%d'), end_date.strftime('%Y-%m-%d'))
    return data

def save_data_to_csv(data, filename):
    df = pd.DataFrame(data)
    df.to_csv(filename, index=False)

def main():
    symbol = "NIFTY"
    data = fetch_historical_data(symbol)
    save_data_to_csv(data, f"{symbol}_data.csv")

if __name__ == "__main__":
    main()