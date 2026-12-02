from matplotlib import pyplot as plt
import pandas as pd

def plot_options_data(options_data):
    plt.figure(figsize=(10, 6))
    plt.plot(options_data['date'], options_data['open_interest'], label='Open Interest', color='blue')
    plt.plot(options_data['date'], options_data['price'], label='Price', color='orange')
    plt.title('Options Data Analysis')
    plt.xlabel('Date')
    plt.ylabel('Value')
    plt.legend()
    plt.grid()
    plt.show()

def plot_futures_data(futures_data):
    plt.figure(figsize=(10, 6))
    plt.bar(futures_data['date'], futures_data['volume'], color='green')
    plt.title('Futures Volume Analysis')
    plt.xlabel('Date')
    plt.ylabel('Volume')
    plt.xticks(rotation=45)
    plt.tight_layout()
    plt.show()

def plot_indicators(indicator_data):
    plt.figure(figsize=(10, 6))
    plt.plot(indicator_data['date'], indicator_data['smart_money_score'], label='Smart Money Score', color='purple')
    plt.axhline(y=0, color='red', linestyle='--')
    plt.title('Smart Money Score Over Time')
    plt.xlabel('Date')
    plt.ylabel('Score')
    plt.legend()
    plt.grid()
    plt.show()