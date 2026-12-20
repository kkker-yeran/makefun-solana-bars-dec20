#!/usr/bin/env python3
"""Hourly Solana bot (bars-replay/v1): NDJSON hello/batch/reply/done,
stdlib only, deterministic, long-only. Trend-gated momentum rotation:
vol-normalised 3/8/24h returns + EMA(8/21) + 24h breakout, exhaustion
penalty; regime+vol-targeted exposure; top-5 capped 20%; 4-bar rebalance, 7% band, 6-bar cooldown; -3%/-3.2% stops, 9% halt; >=8-trade guard."""
import json, math, sys
REBALANCE_EVERY,BAND,COOLDOWN,TOP_K,WEIGHT_CAP=4,0.07,6,5,0.20
STOP_LOSS,TRAILING_STOP,DRAWDOWN_HALT,HALT_BARS=0.03,0.032,0.09,24
TARGET_VOL,VOL_CEILING,MIN_TRADES,SLIP_REBAL,SLIP_EXIT,STOP_CD,SINGLE_SCALE=0.010,0.022,8,150,500,10,0.5
def ema(v,span):
    a=2.0/(span+1.0); out=v[0]
    for x in v[1:]: out=a*x+(1-a)*out
    return out
def pstdev(v):
    m=sum(v)/len(v) if v else 0.0
    return math.sqrt(sum((x-m)**2 for x in v)/len(v)) if len(v)>1 else 0.0
def median(v):
    s=sorted(v); n=len(s); return s[n//2] if n%2 else 0.5*(s[n//2-1]+s[n//2])
class Bot:
    def __init__(self,hello):
        self.symbols={s["symbol"]:s for s in hello["symbols"]}
        self.quote_scale=int(hello["capital"]["quote_scale"])
        self.max_orders=int(hello["caps"]["max_orders_per_bar"])
        self.max_weight=int(hello["caps"]["max_weight_bps"])/10000.0
        self.min_notional=int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars=int(hello.get("warmup_bars",0) or 0)
        self.history={s:[] for s in self.symbols}; self.latest_close={}
        self.positions={}; self.cash=int(hello["capital"]["quote_units"])
        self.equity=self.cash; self.peak_close={}
        self.last_trade_seq={s:-10**9 for s in self.symbols}
        self.stop_until_seq={s:-1 for s in self.symbols}
        self.last_rebalance_seq=-10**9; self.filled_trades=0
        self.peak_equity=self.equity; self.halt_until_seq=-1; self.n=0
    def position_value(self,sym):
        pos,close=self.positions.get(sym),self.latest_close.get(sym)
        if not pos or close is None: return 0
        m=self.symbols[sym]
        return pos[0]*close*10**self.quote_scale//10**(int(m["qty_scale"])+int(m["price_scale"]))
    def weight(self,sym): return self.position_value(sym)/self.equity if self.equity else 0.0
    def score_symbols(self):  # {sym:(score,r3,r8,vol,above_trend)}
        out={}
        for sym in sorted(self.symbols):
            h=self.history[sym]
            if len(h)<4: continue
            ret=lambda hrs: math.log(h[-1]/h[-1-min(hrs,len(h)-1)])
            r3,r8,r24=ret(3),ret(8),ret(24)
            hourly=[math.log(h[i]/h[i-1]) for i in range(max(1,len(h)-18),len(h))]
            vol=max(pstdev(hourly),0.003)
            fast,slow=ema(h[-21:],8),ema(h[-21:],21)
            breakout=0.35 if h[-1]>=0.995*max(h[-24:]) else 0.0
            moves=hourly[-14:]
            up=sum(1 for m in moves if m>0)/len(moves) if moves else 0.5
            score=((0.7*r3+1.4*r8+0.6*r24)/(vol*math.sqrt(8.0))
                   +0.25*(1.0 if fast>slow else -1.0)+breakout-(0.6 if up>0.78 else 0.0))
            out[sym]=(score,r3,r8,vol,h[-1]>slow)
        return out
    def target_weights(self,scores):
        if not scores: return {}
        mr8=median([v[2] for v in scores.values()])
        breadth=sum(1 for v in scores.values() if v[2]>0)/len(scores)
        exposure=(0.98 if mr8>0.01 and breadth>=0.55 else 0.75 if mr8>0
                  else 0.25 if mr8>-0.01 else 0.0)
        mvol=median([v[3] for v in scores.values()])
        exposure*=max(0.35,min(1.0,TARGET_VOL/max(mvol,1e-9)))
        if exposure<=0: return {}
        ranked=sorted(scores.items(),key=lambda kv:(-kv[1][0],kv[0]))
        chosen=[(s,v) for s,v in ranked[:TOP_K] if v[0]>0 and v[2]>0
                and v[1]>-0.008 and v[4] and (v[3]<=VOL_CEILING or self.weight(s)>0.001)]
        if not chosen: return {}
        if len(chosen)==1: exposure*=SINGLE_SCALE
        cap=min(WEIGHT_CAP,self.max_weight-0.005)
        raw={s:max(v[0],0.05)/max(v[3],0.004) for s,v in chosen}
        total=sum(raw.values())
        targets={s:min(cap,exposure*raw[s]/total) for s in raw}
        excess=exposure-sum(targets.values())
        for s in sorted(raw,key=lambda s:-raw[s]):
            if excess<=0: break
            add=min(cap-targets[s],excess); targets[s]+=add; excess-=add
        return targets
    def _order(self,side,sym,amount,slip):
        self.n+=1
        key="notional_quote_units" if side=="buy" else "qty"
        return {"side":side,"client_id":"o%d"%self.n,"symbol":sym,
                key:str(int(amount)),"max_slippage_bps":int(slip)}
    def decide(self,seq):
        orders,stopped=[],set()
        self.peak_equity=max(self.peak_equity,self.equity)
        if (self.peak_equity and self.positions
                and self.equity<(1-DRAWDOWN_HALT)*self.peak_equity):
            self.halt_until_seq=seq+HALT_BARS; self.peak_equity=self.equity
            return [self._order("sell",s,self.positions[s][0],SLIP_EXIT)
                    for s in sorted(self.positions)][:self.max_orders]
        for sym in sorted(self.positions):  # stops every bar
            qty,cost=self.positions[sym]; close=self.latest_close.get(sym)
            if close is None or qty<=0: continue
            self.peak_close[sym]=max(self.peak_close.get(sym,close),close)
            if ((cost>0 and self.position_value(sym)<=(1-STOP_LOSS)*cost)
                    or close<=(1-TRAILING_STOP)*self.peak_close[sym]):
                orders.append(self._order("sell",sym,qty,SLIP_EXIT))
                stopped.add(sym); self.last_trade_seq[sym]=seq
                self.stop_until_seq[sym]=seq+STOP_CD
        if seq>self.halt_until_seq and seq-self.last_rebalance_seq>=REBALANCE_EVERY:
            targets=self.target_weights(self.score_symbols()); buys=[]
            for sym in sorted(self.symbols):
                if sym in stopped: continue
                cur=self.weight(sym); diff=targets.get(sym,0.0)-cur
                if abs(diff)<BAND: continue
                if seq-self.last_trade_seq[sym]<COOLDOWN and abs(diff)<0.10: continue
                if diff>0:
                    if seq<=self.stop_until_seq.get(sym,-1): continue
                    room=(self.max_weight-0.005)*self.equity-self.position_value(sym)
                    notional=int(min(diff*self.equity,room))
                    if notional>=max(self.min_notional,int(0.01*self.equity)):
                        buys.append((sym,notional))
                elif cur>0.001:
                    qty=self.positions[sym][0]
                    sell=qty if -diff>=0.999*cur else int(qty*(-diff/cur))
                    if sell>0:
                        orders.append(self._order("sell",sym,sell,SLIP_REBAL))
                        self.last_trade_seq[sym]=seq
            budget=int(self.cash*0.995); total=sum(n for _,n in buys)  # sells don't fund buys
            for sym,notional in buys:
                if total>budget and total>0:
                    notional=int(notional*budget/total)
                if notional>=self.min_notional:
                    orders.append(self._order("buy",sym,notional,SLIP_REBAL))
                    self.last_trade_seq[sym]=seq
            if orders: self.last_rebalance_seq=seq
        if not orders and seq-self.warmup_bars>=18 and self.filled_trades<MIN_TRADES:
            sym="SOL" if "SOL" in self.symbols else sorted(self.symbols)[0]
            if sym in self.latest_close:
                if self.weight(sym)>0.03:
                    qty=self.positions[sym][0]//2
                    if qty>0: orders.append(self._order("sell",sym,qty,SLIP_EXIT))
                else:
                    notional=int(0.03*self.equity)
                    if self.min_notional<=notional<=self.cash:
                        orders.append(self._order("buy",sym,notional,SLIP_EXIT))
        return orders[:self.max_orders]
    def on_batch(self,batch):
        seq=int(batch["seq"])
        for bar in batch.get("bars",[]):
            sym=bar["symbol"]
            if sym in self.symbols and int(bar["c"])>0:
                self.latest_close[sym]=int(bar["c"])
                self.history[sym].append(int(bar["c"]))
                del self.history[sym][:-96]
        self.filled_trades+=sum(1 for f in batch.get("fills",[]) if f.get("status")=="filled")
        acct=batch["account"]
        self.cash=int(acct["cash_quote_units"]); self.equity=int(acct["equity_quote_units"])
        self.positions={p["symbol"]:(int(p["qty"]),int(p["cost_quote_units"]))
                        for p in acct.get("positions",[]) if int(p["qty"])>0}
        self.peak_close={s:v for s,v in self.peak_close.items() if s in self.positions}
        return [] if seq<self.warmup_bars else self.decide(seq)
def main():
    bot=None
    for line in sys.stdin.buffer:
        if not line.strip(): continue
        try: msg=json.loads(line)
        except ValueError: continue
        kind=msg.get("type") if isinstance(msg,dict) else None
        if kind=="hello": bot=Bot(msg)
        elif kind=="batch":
            try: orders=bot.on_batch(msg) if bot else []
            except Exception: orders=[]  # exactly one reply per batch
            sys.stdout.write(json.dumps({"type":"reply","seq":int(msg["seq"]),
                "orders":orders},separators=(",",":"))+"\n"); sys.stdout.flush()
        elif kind=="done": break
if __name__=="__main__": main()
