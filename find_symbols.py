import os, sys
sys.path.insert(0, r'C:\Users\e108248\nse_trading_bot')
os.chdir(r'C:\Users\e108248\nse_trading_bot')
from dotenv import load_dotenv; load_dotenv()
from fyers_apiv3 import fyersModel
fyers=fyersModel.FyersModel(client_id=os.getenv('FYERS_CLIENT_ID'),token=os.getenv('FYERS_ACCESS_TOKEN'),log_path='',is_async=False)

# Get 30-Jun expiry chain
r = fyers.optionchain({'symbol':'NSE:NIFTY50-INDEX','strikecount':3,'timestamp':'1782813600'})
opts = r.get('data',{}).get('optionsChain',[])
spot = 24056
atm  = round(spot / 50) * 50

print(f"Spot: {spot}  ATM: {atm}")
print(f"Total options: {len(opts)}")
if opts:
    print("Keys in first option:", list(opts[0].keys()))
    print("First option:", opts[0])

ce_sym = pe_sym = None
for o in opts[:30]:
    # Try various field name formats
    s = o.get('strikePrice') or o.get('strike_price') or o.get('strike')
    t = o.get('optionType','') or o.get('option_type','') or o.get('type','')
    sym = o.get('symbol','') or o.get('fyToken','')
    ltp = o.get('ltp', 0)
    # Detect type from symbol
    if not t and sym:
        if sym.endswith('CE'): t = 'CE'
        elif sym.endswith('PE'): t = 'PE'
    # Detect strike from symbol
    if not s and sym and t:
        try:
            s = int(sym.replace('NSE:NIFTY','').replace('26JUN','').replace('CE','').replace('PE',''))
        except: pass
    print(f"  {t} {str(s):>7}  {sym}  ltp={ltp}")
    if s == atm:
        if t == 'CE': ce_sym = sym
        if t == 'PE': pe_sym = sym

print()
print("ATM CE:", ce_sym)
print("ATM PE:", pe_sym)

# Verify data fetch
if ce_sym:
    from data.fyers_client import FyersClient
    client = FyersClient(os.getenv('FYERS_CLIENT_ID'), os.getenv('FYERS_ACCESS_TOKEN'))
    df = client.get_ohlcv(ce_sym, '5minute', days=3)
    print("CE data fetch:", 'OK rows=' + str(len(df)) if df is not None else 'FAIL')
