"""Replay made-up buys and verified results through an in-memory lab desk."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from apex_live.astra_rounds import capture
from apex_live.orders import intent


def utc(t):
    return datetime.fromtimestamp(t, UTC)


class Simulation:
    def __init__(self, desk, now, *, scenario=""):
        self.desk = desk
        self.started = now-840 if scenario=="rollover" else now//60*60 - 360
        self.history = []
        self.first = self.started-5*900
        # A winning round, a losing one, no trades, then two wins.
        for i, (orders, won) in enumerate([
            ([(1,6,".92",".03")],True), ([(2,4,".80",".03")],False),
            ([],False), ([(1,6,".885",".05")],True), ([(2,4,".85",".04")],True)
        ]):
            self.open(self.first+i*900,orders)
            self.close(won)
        self.open(self.started,[(1,6,".92",".04"),(2,4,".87",".03")],waiting=scenario=="buy-pending")

    def open(self, start, orders, *, waiting=False):
        self.start, self.end = start, start+900
        self.ticker = utc(self.end).strftime("KXBTC15M-%y%b%d%H%M-%M").upper()
        self.initial = self.desk.view()
        for n,qty,price,fee in orders:
            sent = utc(start+250+20*n)
            confirmed = sent+timedelta(seconds=2)
            self.desk.clock = lambda: confirmed
            req = intent(self.ticker,"yes",D(qty),D(price),"buy",utc(self.end).isoformat(),sent)
            self.desk.save(dict(self.desk.slots[n],last_market=self.ticker,pending=req),None)
            if waiting and n == 2:
                continue
            self.desk.apply_fill(self.desk.slots[n],dict(qty=str(qty),gross=str(D(qty)*D(price)),fees=fee))

    def quote(self, now, won=True):
        stamp=now*1000
        target=97000+((self.start-self.started)//900)*35
        value = target+(150 if won else -65)
        elapsed = now-self.start
        return dict(now=stamp,market=dict(open=self.start*1000,close=self.end*1000,ticker=self.ticker,
                    target=target,strike_type="greater_or_equal"),
                    price=dict(at=stamp,value=value,average=value-45),
                    asks=dict(at=stamp,yes=92 if won else 9,no=8.1 if won else 92),
                    points=[[(self.start+i)*1000,round(value-(elapsed-i)*.46+(i%19-9)*.4,2)]
                            for i in range(elapsed+1)])

    def close(self, won):
        view = self.desk.view()
        self.desk.clock = lambda: utc(self.end)
        if self.desk.positions(self.ticker):
            self.desk.settle(self.ticker,D(self.desk.aggregate(self.ticker)["qty"]) if won else D(0))
        self.history.append(self.record(view,self.quote(self.end-1,won),self.end-1,self.desk.view()))

    def record(self, view, market, now, settled=None):
        # Unassigned fixture cash stays outside the two recipe budgets.
        cash = D(25) + view["totals"]["cash"] + view["totals"]["reserved"]
        return capture(self.initial,view,market,now,settled=settled,account_cash=cash)

    def tick(self, now):
        while now >= self.end:
            self.close(True)
            self.open(self.end,[])
        return self.quote(now)
