"""Hypothetical binary-contract calculations; no market backtest or live trading.

Fee assumptions: standard Kalshi multiplier M=1, taker quadratic fee coefficient
0.07, one fill at a single price; direct-member precision $0.0001 or non-direct
$0.01. Does not model partial-fill accumulator rebates, latency, or exits.
"""
from decimal import Decimal, ROUND_CEILING
from math import sqrt, log, ceil
from pathlib import Path
import json
from scipy.stats import binom, beta, norm
import numpy as np

D = Decimal

def single_fill_cost(q, count=1, precision='0.0001'):
    price, quantity, unit = D(str(q)), D(str(count)), D(precision)
    fee = (D('0.07') * quantity * price * (1-price)).quantize(D('0.000001'), rounding=ROUND_CEILING)
    total = (quantity*price+fee).quantize(unit, rounding=ROUND_CEILING)
    return float(total), float(total-quantity*price)

def wilson(k,n,confidence=.95):
    z=norm.ppf(1-(1-confidence)/2)
    p=k/n
    center=(p+z*z/(2*n))/(1+z*z/n)
    radius=z*sqrt(p*(1-p)/n+z*z/(4*n*n))/(1+z*z/n)
    return [float(center-radius),float(center+radius)]

def first_exact_power_n(p0, p1=.6, alpha=.05, target=.8, maxn=10000):
    for n in range(1,maxn+1):
        cutoff=int(binom.isf(alpha,n,p0))+1
        power=float(binom.sf(cutoff-1,n,p1))
        if power>=target:
            return {'n':n,'required_wins':cutoff,'power':power,'null_rejection_probability':float(binom.sf(cutoff-1,n,p0))}

out={'assumptions':{'true_probability_hypothetical':.60,'payoff':1,'fee_multiplier':1,'hold_to_settlement':True,'slippage':0,'history_used':False}}
out['fee_table']=[]
for q in [.4,.5,.55,.6,.65,.8]:
    row={'price':q,'unrounded_fee_per_contract':.07*q*(1-q)}
    for tag,precision in [('direct','0.0001'),('non_direct','0.01')]:
        for count in [1,100]:
            cost,fee=single_fill_cost(q,count,precision)
            row[f'{tag}_{count}']={'total_fee':fee,'cost_per_contract':cost/count,'breakeven_win_rate':cost/count,'ev_per_contract_at_p60':.6-cost/count}
    out['fee_table'].append(row)

out['intervals']=[{'n':n,'wins':int(.6*n),'wilson_95_two_sided':wilson(int(.6*n),n),'exact_95_one_sided_lower':float(beta.ppf(.05,int(.6*n),n-int(.6*n)+1))} for n in [100,200,500,1000,2000,5000]]
out['two_wins_of_two_exact_95_two_sided_lower']=float(beta.ppf(.025,2,1))
out['sample_sizes']=[]
for q in [.5,.55]:
    c=single_fill_cost(q,100)[0]/100
    normal=((norm.ppf(.95)*sqrt(c*(1-c))+norm.ppf(.8)*sqrt(.6*.4))/(.6-c))**2
    normal_two=((norm.ppf(.975)*sqrt(c*(1-c))+norm.ppf(.8)*sqrt(.6*.4))/(.6-c))**2
    normal_90=((norm.ppf(.95)*sqrt(c*(1-c))+norm.ppf(.9)*sqrt(.6*.4))/(.6-c))**2
    normal_bonf=((norm.ppf(1-.05/100)*sqrt(c*(1-c))+norm.ppf(.8)*sqrt(.6*.4))/(.6-c))**2
    out['sample_sizes'].append({'q':q,'p0':c,'normal_80pct_power_one_sided5pct':ceil(normal),'normal_80pct_power_two_sided5pct':ceil(normal_two),'normal_90pct_power_one_sided5pct':ceil(normal_90),'normal_80pct_power_one_sided_bonf100':ceil(normal_bonf),'first_exact_80pct_power_n':first_exact_power_n(c)})

q=.55
c=single_fill_cost(q,100)[0]/100
b=(1-c)/c
full_kelly=(.6-c)/(1-c)
out['kelly']={'q':q,'all_in_cost':c,'win_net_per_risk_dollar':b,'p_assumption':.6,'full_kelly_bankroll_fraction_risked':full_kelly,'quarter_kelly_fraction':full_kelly/4}

out['fixed_1000_trade_10contract_scenarios']=[]
for p in [.50,.55,.567325,.58,.60]:
    n,qty=1000,10
    # Exactly 10 contracts per order, using its own actual per-order rounded cost.
    total_cost=single_fill_cost(q,qty)[0]
    expected=n*(qty*p-total_cost)
    cost_per=total_cost/qty
    max_wins_for_loss=ceil(n*cost_per)-1
    row={'p':p,'number_trades':n,'contracts_per_trade':qty,'all_in_order_cost':total_cost,'expected_net_profit':expected,'standard_deviation_profit':qty*sqrt(n*p*(1-p)),'probability_of_net_loss':float(binom.cdf(max_wins_for_loss,n,p)), 'profit_5th_percentile':float(qty*binom.ppf(.05,n,p)-n*total_cost), 'profit_95th_percentile':float(qty*binom.ppf(.95,n,p)-n*total_cost)}
    out['fixed_1000_trade_10contract_scenarios'].append(row)

# Exact terminal bankroll distribution for constant fractional stakes, assuming
# divisible positions and unrounded large-batch cost, not a real order simulator.
out['fractional_1000_trade_scenarios']=[]
for p in [.55,.58,.60]:
    for fraction in [.005,.01,full_kelly/4,full_kelly]:
        n=1000
        lose_log=log(1-fraction)
        win_log=log(1+fraction*b)
        break_wins=-n*lose_log/(win_log-lose_log)
        p_loss=float(binom.cdf(ceil(break_wins)-1,n,p))
        multipliers={str(v):float(np.exp(binom.ppf(v,n,p)*win_log+(n-binom.ppf(v,n,p))*lose_log)) for v in [.05,.5,.95]}
        out['fractional_1000_trade_scenarios'].append({'p':p,'fraction_at_risk':fraction,'probability_finish_below_start':p_loss,'mean_terminal_multiple':(1+fraction*(p*b-(1-p)))**n,'terminal_multiple_quantiles':multipliers})

out['sample_collection']={'calendar_30day_months_assumption':True,'events_per_day':96,'six_month_events':96*180,'eight_month_events':96*240,'six_month_5pct_trade_filter':96*180*.05,'eight_month_5pct_trade_filter':96*240*.05,'six_month_10pct_trade_filter':96*180*.10,'eight_month_10pct_trade_filter':96*240*.10}
out['multiple_testing_null_at_least_one_false_positive']={str(n):1-.95**n for n in [20,100,1000]}

Path(__file__).with_name('quant_results.json').write_text(json.dumps(out,indent=2)+'\n')
print(json.dumps(out,indent=2))
