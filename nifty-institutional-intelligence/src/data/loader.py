def load_data(file_path):
    import pandas as pd
    
    # Load the data from the specified file path
    data = pd.read_csv(file_path)
    
    # Perform any necessary parsing or transformations
    # For example, converting date columns to datetime objects
    if 'date' in data.columns:
        data['date'] = pd.to_datetime(data['date'])
    
    return data

def save_data_to_db(data, db_connection):
    import duckdb
    
    # Save the DataFrame to a DuckDB database
    duckdb.sql("CREATE TABLE IF NOT EXISTS market_data AS SELECT * FROM data", connection=db_connection)
    duckdb.sql("INSERT INTO market_data SELECT * FROM data", connection=db_connection)

def load_historical_data(db_connection):
    import duckdb
    
    # Load historical data from the DuckDB database
    historical_data = duckdb.sql("SELECT * FROM market_data", connection=db_connection).df()
    
    return historical_data