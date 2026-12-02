# Nifty Institutional Intelligence Platform

This project aims to build an Institutional Intelligence Platform for Nifty Futures & Options, providing automated data analysis, reporting, and a user-friendly dashboard using Streamlit.

## Project Structure

```
nifty-institutional-intelligence
├── src
│   ├── data
│   ├── analysis
│   ├── reporting
│   ├── dashboard
│   └── config
├── tests
├── notebooks
├── data
├── requirements.txt
├── pyproject.toml
├── .env.example
├── .gitignore
└── README.md
```

## Features

- **Automated Data Fetching**: Download NSE reports and data automatically after market close.
- **Data Loading**: Parse and load the downloaded data into structured datasets.
- **Data Storage**: Manage historical data storage using DuckDB.
- **Analytics**: Analyze options and futures data, including calculations for option writing, PCR, futures build-up detection, and institutional positioning.
- **Indicators**: Calculate various trading indicators such as Smart Money Score and Max Pain.
- **Reporting**: Generate PDF and Excel reports with charts and tables summarizing the analysis.
- **Dashboard**: Interactive Streamlit dashboard for visualizing data and insights.

## Installation

1. Clone the repository:
   ```
   git clone https://github.com/yourusername/nifty-institutional-intelligence.git
   cd nifty-institutional-intelligence
   ```

2. Install the required packages:
   ```
   pip install -r requirements.txt
   ```

3. Set up environment variables by copying `.env.example` to `.env` and updating the values as needed.

## Usage

To run the Streamlit dashboard, execute the following command:
```
streamlit run src/dashboard/app.py
```

## Testing

Run the tests using:
```
pytest
```

## Contributing

Contributions are welcome! Please open an issue or submit a pull request for any enhancements or bug fixes.

## License

This project is licensed under the MIT License. See the LICENSE file for more details.