from duckdb import connect

class DataStorage:
    def __init__(self, db_path='nifty_data.db'):
        self.connection = connect(db_path)

    def create_table(self):
        self.connection.execute("""
        CREATE TABLE IF NOT EXISTS nifty_data (
            id INTEGER PRIMARY KEY,
            timestamp TIMESTAMP,
            symbol VARCHAR,
            open_price FLOAT,
            high_price FLOAT,
            low_price FLOAT,
            close_price FLOAT,
            volume INTEGER
        )
        """)

    def insert_data(self, data):
        self.connection.executemany("""
        INSERT INTO nifty_data (timestamp, symbol, open_price, high_price, low_price, close_price, volume)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, data)

    def fetch_data(self, query):
        return self.connection.execute(query).fetchall()

    def close_connection(self):
        self.connection.close()