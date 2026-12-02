"""Correctness proofs for the arb math on synthetic books."""
from .arb import walk, optimise_basket, binary_arbs, negrisk_arbs

def approx(a,b,t=1e-6): assert abs(a-b)<t, f"{a} != {b}"

def run():
    # 1. fee formula matches published table: 100 shares @0.50, rate .05 -> $1.25
    approx(walk([(0.5,100)],100,0.05,"buy")[0], 50+1.25)
    approx(walk([(0.5,100)],100,0.01,"buy")[0], 50+0.25)
    approx(walk([(0.99,100)],100,0.05,"buy")[0], 99+0.0495)   # table: $0.05
    approx(walk([(0.30,100)],100,0.05,"sell")[0], 30-1.05)    # symmetric at .70
    approx(walk([(0.70,100)],100,0.05,"sell")[0], 70-1.05)

    # 2. depth-aware optimum: only the first 100 shares are profitable
    legs=[([(0.40,100),(0.60,1000)],0.0), ([(0.55,1000)],0.0)]
    b=optimise_basket(legs,1.0,"buy")
    approx(b["shares"],100); approx(b["profit"],5.0); approx(b["capital"],95.0)

    # 3. fees must kill a gross 1c edge at mid prices
    m={"yes":"Y","no":"N","fee_rate":0.05,"question":"q","group":"g","event_title":"e",
       "event_slug":"e","min_size":5,"end":"2026-12-31T00:00:00Z","vol24":0}
    books={"Y":{"asks":[(0.48,1000)],"bids":[(0.47,1000)]},
           "N":{"asks":[(0.51,1000)],"bids":[(0.50,1000)]}}
    assert binary_arbs(m,books)==[], "fee-blind false positive!"
    m0=dict(m, fee_rate=0.0)
    a=binary_arbs(m0,books)
    assert len(a)==1 and a[0]["type"]=="BINARY_BUY_BOTH"
    approx(a[0]["profit"],10.0); approx(a[0]["shares"],1000)

    # 4. fee-free geopolitics: 0.5c edge survives
    m1=dict(m, fee_rate=0.0)
    books2={"Y":{"asks":[(0.497,5000)],"bids":[]},"N":{"asks":[(0.498,5000)],"bids":[]}}
    a=binary_arbs(m1,books2); approx(a[0]["profit"],25.0)

    # 5. negRisk short-YES basket: mint $1, sell 1.05
    g=[{"yes":f"Y{i}","no":f"N{i}","fee_rate":0.0,"group":f"o{i}","event_title":"E",
        "event_slug":"e","min_size":5,"end":"2026-12-31T00:00:00Z","vol24":0,
        "other_outcome":False,"question":f"o{i}"} for i in range(3)]
    bk={}
    for i,p in enumerate([0.40,0.35,0.30]):
        bk[f"Y{i}"]={"asks":[(p+0.01,1000)],"bids":[(p,1000)]}
        bk[f"N{i}"]={"asks":[(1-p+0.01,1000)],"bids":[(1-p-0.01,1000)]}
    res=negrisk_arbs(g,bk)
    s=[x for x in res if x["type"]=="NEGRISK_SHORT_YES"][0]
    approx(s["profit"],50.0); approx(s["shares"],1000); approx(s["capital"],1000.0)
    assert s["risk"]=="none"
    # long-YES must be flagged when there is no explicit Other leg
    g2=[dict(x) for x in g]
    bk2={k:{"asks":[(0.30,1000)],"bids":[(0.29,1000)]} for k in bk}
    ly=[x for x in negrisk_arbs(g2,bk2) if x["type"]=="NEGRISK_LONG_YES"]
    assert ly and ly[0]["risk"]=="exhaustiveness"
    g3=[dict(x, other_outcome=(i==2)) for i,x in enumerate(g)]
    ly=[x for x in negrisk_arbs(g3,bk2) if x["type"]=="NEGRISK_LONG_YES"]
    assert ly and ly[0]["risk"]=="none"
    print("selftest: all arbitrage math assertions passed")

if __name__=="__main__": run()
