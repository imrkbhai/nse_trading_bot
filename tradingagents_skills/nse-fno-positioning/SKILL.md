---
name: nse-fno-positioning
description: Read Indian index positioning before the next NSE session from the NSE BOT dashboard's own data - FII/FPI and DII cash flows, participant-wise F&O open interest (FII, DII, Pro, Client) and overnight global cues - and turn it into a dated, sourced next-day bias for NIFTY/BANKNIFTY. Use for questions about FII/DII activity, F&O positioning, "how will NIFTY open", or the market bias for tomorrow.
license: Apache-2.0
metadata:
  author: nse_trading_bot
  data: references/latest.md (rewritten by the NSE BOT dashboard before each research run)
---

# NSE F&O positioning

Research only. Never place or suggest placing orders; describe a bias and the evidence for it.

## Data

Read `references/latest.md` first. It is written by the NSE BOT dashboard just before this run and holds:

- **Cash market (provisional)**: FII/FPI and DII buy, sell and net in ₹ crore, by report date, from NSE.
  A line saying the figures come from a saved report means NSE was unreachable and these are the last
  downloaded figures; say so.
- **Participant-wise open interest**: contracts outstanding at the close for FII, DII, Pro and Client:
  index futures long/short/net and long %, stock futures net, index call and put net, and the change
  from the previous session. Source: NSE's `fao_participant_oi` file.
- **Global cues**: GIFT Nifty (with its gap to the last NIFTY close), US and Asian indices, US 10Y yield,
  dollar index, VIX, crude, gold and USD/INR, each tagged supportive or adverse for Indian equities.

Every section carries its own date or timestamp. If a section is missing or stale (older than the last
trading day), say so plainly and do not fill the gap with assumptions. Use your data tools only to add
context such as news or the NIFTY trend, and cite them separately.

## Method

1. **FII index futures**: net contracts, long %, and the 3-5 session trend of both. Long % under ~30 is a
   heavily short book; a sharp change in net (thousands of contracts) matters more than its level.
2. **FII index options**: call net vs put net and their day changes. Rising long puts or short calls lean
   bearish; the reverse leans bullish. Note hedging as an alternative explanation.
3. **Cash flows**: FII vs DII net. Large FII selling absorbed by DII buying usually means a supported,
   range-bound market. Look at the last few reports, not one day.
4. **Client vs FII**: retail (Client) on the opposite side of FII is common; note it, do not trade it.
5. **Global cues**: GIFT Nifty's gap to the NIFTY close for the likely open, then the supportive/adverse
   tally. Overnight cues mostly affect the open, positioning the following days.
6. **Weigh it**: state agreement or conflict between positioning, flows and cues.

## Answer

- A one-line bias (bullish / mildly bullish / neutral / mildly bearish / bearish) and a confidence
  (low / medium / high) with the two or three facts that decide it.
- A short table of the figures used, each with its date and source.
- What would change the view (levels, flows or events), and the data gaps.
- End with: "Context for research, not investment advice. No orders are placed."
