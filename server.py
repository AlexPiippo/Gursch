#!/usr/bin/env python3
"""
Gursch online – flerspelarserver (bord med länk, i stil med pokernow.com).

Kräver gursch.py (regelfunktionerna) och index.html i samma mapp.

    pip install aiohttp
    python server.py                 # http://localhost:8080
    python server.py --port 9000 --host 0.0.0.0
"""
import argparse
import asyncio
import json
import os
import random
import secrets
import time
import traceback

from aiohttp import web, WSMsgType

from gursch import (SUITS, GROUP_NAMES, Card, analyse, capture_options, classify_play,
                    forced_play, bot_choose, keep_score, rank_name, sort_key, weak_count)
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
ROOMS = {}
TURN_SECONDS = 20

def code_of(c):
    return f"{c.rank}{c.suit}"


def card_json(c):
    return {"c": code_of(c), "n": str(c), "r": c.rank, "s": c.suit}


def fmt(cards):
    return " ".join(str(c) for c in cards)


class Player:
    def __init__(self, seat, name, token, bot=False):
        self.seat, self.name, self.token, self.bot = seat, name, token, bot
        self.ws = None

    @property
    def connected(self):
        return self.bot or (self.ws is not None and not self.ws.closed)


class Prompt:
    def __init__(self, pid, kind, data, validate, bot_fn):
        self.id, self.kind, self.data = pid, kind, data
        self.validate, self.bot_fn = validate, bot_fn
        self.fut = asyncio.get_running_loop().create_future()
        self.deadline = None


# --------------------------------------------------------------------------
# Validatorer (värde från klienten -> (ok, resultat eller felmeddelande))
# --------------------------------------------------------------------------
def v_bool(v):
    return (True, v) if isinstance(v, bool) else (False, "Svara ja eller nej.")


def v_num(lo, hi, allow_none=False):
    def f(v):
        if v is None and allow_none:
            return True, None
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            return True, v
        return False, "Ogiltigt val."
    return f


def v_mult(v):
    if v == "h" or (isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 10):
        return True, v
    return False, "Välj 1-10 eller dolt kort."


class Room:
    def __init__(self, code):
        self.code = code
        self.rng = random.Random()
        self.players = []
        self.host_token = None
        self.task = None
        self.prompts = {}
        self.pid = 0
        self.chat = []
        self.log_lines = []
        self.created = time.time()
        self.started = False
        self.reset_state()

    # ---------- tillstånd ----------
    def reset_state(self):
        self.hands, self.deck, self.discard, self.pending = {}, [], [], []
        self.hidden = None
        self.table = {"upcards": [], "offer": None, "plays": [], "top": None, "k": None, "leader": None}
        self.phase, self.mult_label, self.round, self.result = "Lobby", None, 0, None
        self.dealer = 0
        self.totals = {}
        self.history = []

    @property
    def host(self):
        for p in self.players:
            if p.token == self.host_token:
                return p.seat
        return None

    def nm(self, seat):
        return self.players[seat].name

    def log(self, msg):
        self.log_lines.append(msg)
        del self.log_lines[:-300]

    def table_json(self):
        t = self.table
        offer = t["offer"]
        return {
            "upcards": [{"seat": u["seat"], "card": card_json(u["card"]), "tag": u["tag"]} for u in t["upcards"]],
            "offer": {"seat": offer["seat"], "cards": [card_json(c) for c in offer["cards"]]} if offer else None,
            "plays": [{"seat": p["seat"], "cards": [card_json(c) for c in p["cards"]], "label": p["label"]}
                      for p in t["plays"]],
            "top": t["top"], "top_name": rank_name(t["top"]) if t["top"] else None,
            "k": t["k"], "leader": t["leader"],
        }

    def state_for(self, seat):
        pr = self.prompts.get(seat) if seat is not None else None
        return {
            "t": "state", "room": self.code, "you": seat, "host": self.host, "started": self.started,
            "players": [{
                "seat": p.seat, "name": p.name, "bot": p.bot, "connected": p.connected,
                "total": self.totals.get(p.seat, 0), "cards": len(self.hands.get(p.seat, [])),
                "dealer": self.started and p.seat == self.dealer, "acting": p.seat in self.prompts,
            } for p in self.players],
            "hand": [card_json(c) for c in sorted(self.hands.get(seat, []), key=sort_key)] if seat is not None else [],
            "table": self.table_json(), "phase": self.phase, "mult": self.mult_label, "round": self.round,
            "log": self.log_lines[-80:], "chat": self.chat[-60:],
            "prompt": {"id": pr.id, "kind": pr.kind, "data": pr.data,
                       "left": (max(0.0, round(pr.deadline - time.time(), 1)) if pr.deadline else None)} if pr else None,
            "result": self.result, "deck": len(self.deck), "history": self.history[-30:],
        }

    async def broadcast(self):
        for p in self.players:
            if p.ws is not None and not p.ws.closed:
                try:
                    await p.ws.send_json(self.state_for(p.seat))
                except Exception:
                    pass

    async def update(self, delay=0.0):
        await self.broadcast()
        if delay:
            await asyncio.sleep(delay)

    async def toast(self, seat, msg):
        p = self.players[seat]
        if p.ws is not None and not p.ws.closed:
            try:
                await p.ws.send_json({"t": "toast", "msg": msg})
            except Exception:
                pass

    # ---------- frågor till spelare ----------
    async def ask_seat(self, seat, kind, data, validate, bot_fn, timed=True):
        if self.players[seat].bot:
            return bot_fn()
        self.pid += 1
        pr = Prompt(self.pid, kind, data, validate, bot_fn)
        pr.deadline = time.time() + TURN_SECONDS if timed else None
        self.prompts[seat] = pr
        await self.broadcast()
        try:
            if not timed:
                return await pr.fut
            done, _ = await asyncio.wait([pr.fut], timeout=TURN_SECONDS)
            if done:
                return pr.fut.result()
            res = pr.bot_fn()  # tiden är slut -> spela automatiskt
            pr.fut.set_result(res)
            self.log(f"{self.nm(seat)} hann inte svara – spelar automatiskt.")
            return res
        finally:
            self.prompts.pop(seat, None)

    async def takeover(self, seat):
        p = self.players[seat]
        p.bot = True
        pr = self.prompts.get(seat)
        if pr and not pr.fut.done():
            pr.fut.set_result(pr.bot_fn())
        self.log(f"{p.name} ersätts av en bot.")
        await self.broadcast()

    def pick(self, seat, codes):
        if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
            return None
        m = {code_of(c): c for c in self.hands[seat]}
        if len(set(codes)) != len(codes) or any(c not in m for c in codes):
            return None
        return [m[c] for c in codes]

    # ---------- kortlek ----------
    def new_deck(self):
        self.deck = [Card(r, s) for r in range(2, 15) for s in SUITS]
        self.rng.shuffle(self.deck)
        self.discard, self.pending = [], []

    def refill(self, n):
        pool, self.discard = self.discard, []
        if len(self.deck) + len(pool) < n:
            pool += self.pending
            self.pending = []
        self.rng.shuffle(pool)
        self.deck = pool + self.deck

    def bot_wants(self, seat, offered):
        ranks = {c.rank for c in self.hands[seat]}
        if len(offered) == 1:
            c = offered[0]
            return c.is_seven or c.rank in ranks or c.rank <= 6
        return any(c.is_seven for c in offered) or sum(c.points for c in offered) / len(offered) <= 8

    async def deliver(self, seat, n):
        shortage = len(self.deck) < n
        if shortage:
            self.refill(n)
            self.log(f"Leken tog slut – slängda högen blandas. Alla {n} kort delas uppvända.")
        if n == 1 or shortage:
            offered = [self.deck.pop() for _ in range(n)]
            self.table["offer"] = {"seat": seat, "cards": offered}
            self.log(f"Uppvänt till {self.nm(seat)}: {fmt(offered)}")
            take = await self.ask_seat(seat, "offer", {"cards": [card_json(c) for c in offered]},
                                       v_bool, lambda: self.bot_wants(seat, offered))
            self.table["offer"] = None
            if take:
                self.log(f"{self.nm(seat)} tar emot {'kortet' if n == 1 else 'korten'}.")
                return offered
            self.log(f"{self.nm(seat)} tackar nej och får nedvända kort.")
            self.discard += offered
            if len(self.deck) < n:
                self.refill(n)
        return [self.deck.pop() for _ in range(n)]

    async def exchange(self, discards, order):
        for cards in discards.values():
            self.pending += cards
        for seat in order:
            if seat not in discards:
                continue
            new = await self.deliver(seat, len(discards[seat]))
            self.hands[seat] += new
            await self.toast(seat, f"Du fick: {fmt(new)}")
            await self.update()
        self.discard += self.pending
        self.pending = []

    async def choose_discard(self, seat, n):
        hand = self.hands[seat]

        def val(v):
            cards = self.pick(seat, v)
            if cards is None or len(cards) != n:
                return False, f"Välj exakt {n} kort."
            return True, cards

        def bot():
            return sorted(hand, key=lambda c: keep_score(c, hand))[:n]

        cards = await self.ask_seat(seat, "discard", {"n": n}, val, bot)
        for c in cards:
            hand.remove(c)
        return cards

    # ---------- byten ----------
    def bot_call(self, seat):
        w = weak_count(self.hands[seat])
        return min(w, 5) if w >= 1 else 0

    async def negotiate(self, parts, label):
        self.phase = f"{label}: förhandling"
        self.log(f"--- {label}: {', '.join(self.nm(s) for s in parts)} ---")
        props = dict(zip(parts, await asyncio.gather(*(
            self.ask_seat(s, "propose", {}, v_num(0, 5), lambda s=s: self.bot_call(s)) for s in parts))))
        for s in parts:
            self.log(f"{self.nm(s)} säger: {'game' if props[s] == 0 else str(props[s]) + ' kort'}")
        if 0 in props.values():
            self.log("Någon sa game – spelet startar!")
            return 0
        for _ in range(8):
            if len(set(props.values())) == 1:
                break
            shown = {str(s): props[s] for s in parts}
            mn = min(props.values())
            news = await asyncio.gather(*(
                self.ask_seat(s, "revise", {"proposals": shown, "mine": props[s]},
                              v_num(0, 5, allow_none=True),
                              lambda s=s: (mn if props[s] > mn else None)) for s in parts))
            changed = False
            for s, new in zip(parts, news):
                if new is not None and new != props[s]:
                    props[s], changed = new, True
                    self.log(f"{self.nm(s)} ändrar till: {'game' if new == 0 else str(new) + ' kort'}")
            if 0 in props.values():
                self.log("Någon sa game – spelet startar!")
                return 0
            if not changed:
                break
        n = min(props.values())
        self.log(f"Överenskommet: {n} kort byts.")
        return n

    async def run_exchanges(self, order, winner):
        hands = self.hands
        participants = set()

        # helgardering (inga klädda kort/ess) avgörs samtidigt som vinnaren av floppen väljer
        cand = [s for s in order if all(c.rank < 11 for c in hands[s])]
        self.phase = "Byte 1"
        self.log("--- Byte 1 ---")

        def call_val(v):
            if isinstance(v, dict):
                n_, full_ = v.get("n"), v.get("full", False)
                if (isinstance(n_, int) and not isinstance(n_, bool) and 0 <= n_ <= 5
                        and isinstance(full_, bool)):
                    return True, (n_, full_)
                return False, "Ogiltigt val."
            ok, res_ = v_num(0, 5)(v)
            return (True, (res_, False)) if ok else (False, res_)

        others_c = [s for s in cand if s != winner]
        res = await asyncio.gather(
            self.ask_seat(winner, "call", {"can_full": winner in cand}, call_val,
                          lambda: (self.bot_call(winner), winner in cand)),
            *(self.ask_seat(s, "full_swap", {}, v_bool, lambda: True) for s in others_c))
        n, win_full = res[0]
        takes = dict(zip(others_c, res[1:]))
        if winner in cand:
            takes[winner] = win_full
        full = {}
        for s in cand:
            if takes.get(s):
                full[s] = list(hands[s])
                hands[s].clear()
                self.log(f"{self.nm(s)} byter alla fem kort (inga klädda kort/ess).")
        if full:
            await self.exchange(full, order)
            participants |= set(full)
        if n == 0:
            self.log(f"{self.nm(winner)} säger game!")
            return
        self.log(f"{self.nm(winner)} slänger {n} kort.")
        rot = order[order.index(winner):] + order[:order.index(winner)]
        others = [s for s in rot[1:] if s not in full]
        joins = await asyncio.gather(*(
            self.ask_seat(s, "join_swap", {"n": n, "who": self.nm(winner)}, v_bool,
                          lambda s=s: weak_count(hands[s]) >= max(1, n - 1)) for s in others))
        joiners = [winner] + [s for s, j in zip(others, joins) if j]
        for s in others:
            self.log(f"{self.nm(s)} slänger {n} kort." if s in joiners else f"{self.nm(s)} slänger inga kort.")
        cards = await asyncio.gather(*(self.choose_discard(s, n) for s in joiners))
        await self.exchange(dict(zip(joiners, cards)), rot)
        participants |= set(joiners)

        # byte 2 och 3
        parts = [s for s in rot if s in participants]
        for label in ("Byte 2", "Byte 3"):
            n = await self.negotiate(parts, label)
            if n == 0:
                return
            cards = await asyncio.gather(*(self.choose_discard(s, n) for s in parts))
            for s in parts:
                self.log(f"{self.nm(s)} slänger {n} kort.")
            await self.exchange(dict(zip(parts, cards)), rot)

    # ---------- spelfasen ----------
    def bot_lead(self, seat):
        hand = self.hands[seat]
        h = len(hand)
        ok, val = analyse(hand)
        if ok:
            v = val if val is not None else 2
            if h == 1 or v <= 8:
                return list(hand), v
        reals = [c for c in hand if not c.is_seven]
        groups = Counter(c.rank for c in reals)
        best = max(groups, key=lambda r: (r * groups[r], r))
        cards = [c for c in reals if c.rank == best]
        if len(cards) >= h:
            cards = cards[:h - 1]
        return cards, best

    async def get_lead(self, seat):
        hand = self.hands[seat]

        def val(v):
            if not isinstance(v, dict):
                return False, "Ogiltigt."
            cards = self.pick(seat, v.get("cards"))
            if not cards:
                return False, "Välj minst ett kort."
            ok, rank = analyse(cards)
            if not ok:
                return False, "Alla utlagda kort måste ha samma värde (7:or är jokrar)."
            if rank is None:
                if len(cards) == len(hand):
                    return True, (cards, 2)
                r = v.get("value")
                if not isinstance(r, int) or isinstance(r, bool) or not 2 <= r <= 14:
                    return False, "Ange vilket värde 7:orna ska ha."
                rank = r
            return True, (cards, rank)

        return await self.ask_seat(seat, "lead", {"hand": len(hand)}, val, lambda: self.bot_lead(seat))

    async def get_response(self, seat, k, top):
        hand = self.hands[seat]

        def val(v):
            if not isinstance(v, dict):
                return False, "Ogiltigt."
            if v.get("forced"):
                return True, forced_play(hand, k, top)
            cards = self.pick(seat, v.get("cards"))
            if cards is None or len(cards) != k:
                return False, f"Välj exakt {k} kort."
            kind, _ = classify_play(hand, cards, top)
            if kind is None:
                return False, (f"Ogiltigt: lägg {k} lika kort högre än {rank_name(top)}, eller – kan du inte det – "
                               f"dina kort högre än {rank_name(top)} och fyll upp med de lägsta.")
            return True, cards

        def bot():
            return bot_choose(hand, k, top)

        forced = [code_of(c) for c in forced_play(hand, k, top)]
        return await self.ask_seat(seat, "respond",
                                   {"k": k, "top": top, "top_name": rank_name(top), "forced": forced}, val, bot)

    async def play_phase(self, leader):
        n = len(self.players)
        while True:
            hand = self.hands[leader]
            self.table.update(plays=[], top=None, k=None, leader=leader)
            self.phase = f"Spel – {self.nm(leader)} leder"
            await self.update()
            cards, top = await self.get_lead(leader)
            k = len(cards)
            goes_out = k == len(hand)
            for c in cards:
                hand.remove(c)
            if goes_out:
                v = analyse(cards)[1] or 2
                self.table["plays"] = [{"seat": leader, "cards": cards, "label": "går ut!"}]
                self.log(f"{self.nm(leader)} lägger ut alla sina kort: {fmt(cards)} och går ut!")
                await self.update(2.0)
                return leader, v, k
            label = f"{GROUP_NAMES.get(k, '')}{rank_name(top)}"
            self.table.update(top=top, k=k)
            self.table["plays"] = [{"seat": leader, "cards": cards, "label": label}]
            self.log(f"{self.nm(leader)} leder med {label}: {fmt(cards)}")
            await self.update(0.9)
            winner = leader
            for i in range(1, n):
                s = (leader + i) % n
                self.phase = f"Spel – {self.nm(s)}s tur"
                h = self.hands[s]
                resp = await self.get_response(s, k, top)
                kind, val = classify_play(h, resp, top)
                for c in resp:
                    h.remove(c)
                if kind == "capture":
                    top, winner = val, s
                    self.table["top"] = top
                    lab = f"{GROUP_NAMES.get(k, '')}{rank_name(val)} – tar ledningen"
                    self.log(f"{self.nm(s)} lägger {lab}: {fmt(resp)}")
                elif kind == "match":
                    winner = s
                    lab = "matchar med 7:a – tar ledningen"
                    self.log(f"{self.nm(s)} matchar {rank_name(top)} med: {fmt(resp)} – tar ledningen")
                else:
                    lab = "kan inte höja"
                    self.log(f"{self.nm(s)} kan inte höja och lägger: {fmt(resp)}")
                self.table["plays"].append({"seat": s, "cards": resp, "label": lab})
                await self.update(0.9 if self.players[s].bot else 0.3)
            self.log(f"{self.nm(winner)} vinner rundan och lägger nästa.")
            self.phase = f"{self.nm(winner)} tar rundan"
            await self.update(1.8)
            leader = winner

    @staticmethod
    def mord(v):
        return 99 if v == "h" else v

    async def negotiate_mult(self):
        parts = list(range(len(self.players)))
        self.phase = f"Runda {self.round}: multipel"
        self.log("--- Multipel: alla föreslår ---")
        label = lambda v: "dolt kort" if v == "h" else f"x{v}"
        props = dict(zip(parts, await asyncio.gather(*(
            self.ask_seat(s, "mult_propose", {}, v_mult, lambda: self.rng.choice([1, 2, 3, "h"]))
            for s in parts))))
        for s in parts:
            self.log(f"{self.nm(s)} föreslår {label(props[s])}")
        for _ in range(6):
            if len(set(props.values())) == 1:
                break
            mn = min(props.values(), key=self.mord)
            shown = {str(s): props[s] for s in parts}
            news = await asyncio.gather(*(
                self.ask_seat(s, "mult_revise", {"proposals": shown, "mine": props[s]},
                              lambda v: (True, None) if v is None else v_mult(v),
                              lambda s=s: (mn if self.mord(props[s]) > self.mord(mn) else None))
                for s in parts))
            changed = False
            for s, new in zip(parts, news):
                if new is not None and new != props[s]:
                    props[s], changed = new, True
                    self.log(f"{self.nm(s)} ändrar till {label(new)}")
            if not changed:
                break
        res = min(props.values(), key=self.mord)
        self.log(f"Överenskommet: {label(res)}")
        return res
    
    # ---------- en hel giv ----------
    async def play_round(self):
        n = len(self.players)
        self.round += 1
        self.result = None
        self.hidden = None
        self.hands = {s: [] for s in range(n)}
        self.table.update(upcards=[], offer=None, plays=[], top=None, k=None, leader=None)
        self.new_deck()
        self.log(f"=== RUNDA {self.round} – giv av {self.nm(self.dealer)} ===")
        mult = await self.negotiate_mult()
        if mult == "h":
            self.hidden = self.deck.pop()
            self.mult_label = "Dolt kort (2–E)"
            self.log("Multipeln avgörs av ett undangömt kort (51 kort i leken).")
        else:
            self.mult_label = f"x{mult}"
            self.log(f"Multipel: x{mult}")

        order = [(self.dealer + 1 + i) % n for i in range(n)]
        self.phase = "Delar ut korten"
        await self.update(0.8)
        first = True
        for _ in range(4):
            for s in order:
                c = self.deck.pop()
                self.hands[s].append(c)
                if first:
                    self.table["upcards"].append({"seat": s, "card": c, "tag": "first"})
                    self.log(f"Första kortet (uppvänt): {c} till {self.nm(s)}")
                    first = False
                    await self.update(2.2)
                else:
                    await self.update(0.25)
        self.phase = "Floppen"
        up = {}
        for s in order:
            c = self.deck.pop()
            self.hands[s].append(c)
            up[s] = c
            self.table["upcards"].append({"seat": s, "card": c, "tag": "flop"})
            self.log(f"{self.nm(s)} får {c} uppvänt")
            await self.update(0.7)
        winner, best = order[0], up[order[0]].rank
        for s in order:
            if up[s].rank >= best:
                winner, best = s, up[s].rank
        self.log(f"{self.nm(winner)} vinner floppen.")
        await self.update(2.0)

        await self.run_exchanges(order, winner)
        self.table["upcards"] = []

        goer, v, goer_k = await self.play_phase(winner)

        raw = {s: (v * goer_k if s == goer else sum(c.points for c in self.hands[s])) for s in range(n)}
        mult_value = self.hidden.rank if self.hidden else mult
        best_raw = min(raw.values())
        rows = []
        for s in range(n):
            score = raw[s] * mult_value
            self.totals[s] = self.totals.get(s, 0) + score
            rows.append({"seat": s, "name": self.nm(s), "out": s == goer, "winner": raw[s] == best_raw,
                         "cards": [str(c) for c in sorted(self.hands[s], key=sort_key)],
                         "raw": raw[s], "score": score, "total": self.totals[s]})
        loser = max(rows, key=lambda r: r["raw"])
        winr = min(rows, key=lambda r: r["raw"])
        self.history.append({"round": self.round, "mult": mult_value, "winner": winr["name"],
                             "loser": loser["name"], "points": (loser["raw"] - winr["raw"]) * mult_value,
                             "tie": loser["raw"] == winr["raw"]})
        self.result = {"round": self.round, "mult": mult_value,
                       "hidden": str(self.hidden) if self.hidden else None, "rows": rows}
        for r in rows:
            self.log(f"{r['name']}: {r['raw']} p x {mult_value} = {r['score']}" + (" – VINNARE" if r["winner"] else ""))
        self.phase = f"Runda {self.round} klar"
        self.table.update(plays=[], top=None, k=None, leader=None)

    async def run(self):
        try:
            while True:
                await self.play_round()
                self.dealer = (self.dealer + 1) % len(self.players)
                hs = self.host
                choice = await self.ask_seat(
                    hs, "next_round", {}, lambda v: (True, v) if v in ("next", "stop") else (False, "Ogiltigt."),
                    lambda: "next", timed=False)
                if choice == "stop":
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
            self.log("Serverfel – spelet avbröts.")
        finally:
            self.started = False
            self.prompts.clear()
            self.phase = "Lobby"
            self.hands, self.table = {}, {"upcards": [], "offer": None, "plays": [], "top": None, "k": None, "leader": None}
            self.hidden = None
            await self.broadcast()

    def start(self):
        self.reset_state()
        self.log_lines.clear()
        self.totals = {p.seat: 0 for p in self.players}
        self.dealer = self.rng.randrange(len(self.players))
        self.started = True
        self.task = asyncio.create_task(self.run())


# --------------------------------------------------------------------------
# HTTP / WebSocket
# --------------------------------------------------------------------------
def new_code():
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(5))
        if code not in ROOMS:
            return code


async def index(request):
    return web.FileResponse(os.path.join(HERE, "index.html"))


async def create_room(request):
    now = time.time()
    for code in [c for c, r in ROOMS.items()
                 if now - r.created > 12 * 3600 and not any(p.connected and not p.bot for p in r.players)]:
        ROOMS.pop(code, None)
    code = new_code()
    ROOMS[code] = Room(code)
    return web.json_response({"code": code})


async def ws_handler(request):
    room = ROOMS.get(request.match_info["code"].upper())
    if room is None:
        raise web.HTTPNotFound()
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8192)
    await ws.prepare(request)
    me = None
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                d = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("t")
            if t == "join":
                token = str(d.get("token") or "")[:64] or secrets.token_hex(8)
                name = (str(d.get("name") or "").strip()[:20]) or "Spelare"
                me = next((p for p in room.players if p.token == token and not p.bot), None)
                if me is None:
                    if room.started or len(room.players) >= 6:
                        await ws.send_json({"t": "error", "msg": "Bordet är fullt eller spelet har redan startat."})
                        continue
                    me = Player(len(room.players), name, token)
                    room.players.append(me)
                    if room.host_token is None:
                        room.host_token = token
                    room.log(f"{name} satte sig vid bordet.")
                me.ws = ws
                await room.broadcast()
                continue
            if me is None:
                continue
            is_host = room.host == me.seat
            if t == "act":
                pr = room.prompts.get(me.seat)
                if pr and pr.id == d.get("id") and not pr.fut.done():
                    ok, res = pr.validate(d.get("value"))
                    if ok:
                        pr.fut.set_result(res)
                    else:
                        await ws.send_json({"t": "error", "msg": res})
            elif t == "add_bot" and is_host and not room.started and len(room.players) < 6:
                k = sum(1 for p in room.players if p.bot) + 1
                room.players.append(Player(len(room.players), f"Bot {k}", secrets.token_hex(8), bot=True))
                await room.broadcast()
            elif t == "remove_bot" and is_host and not room.started:
                seat = d.get("seat")
                if isinstance(seat, int) and 0 <= seat < len(room.players) and room.players[seat].bot:
                    room.players.pop(seat)
                    for i, p in enumerate(room.players):
                        p.seat = i
                    await room.broadcast()
            elif t == "start" and is_host and not room.started and len(room.players) >= 2:
                room.start()
                await room.broadcast()
            elif t == "takeover" and is_host and room.started:
                seat = d.get("seat")
                if isinstance(seat, int) and 0 <= seat < len(room.players) and seat != me.seat \
                        and not room.players[seat].bot:
                    await room.takeover(seat)
            elif t == "chat":
                text = str(d.get("text") or "").strip()[:200]
                if text:
                    room.chat.append({"name": me.name, "text": text})
                    await room.broadcast()
    finally:
        if me is not None and me.ws is ws:
            me.ws = None
            room.log(f"{me.name} tappade anslutningen.")
            await room.broadcast()
    return ws


def make_app():
    app = web.Application()
    app.add_routes([
        web.get("/", index),
        web.get("/r/{code}", index),
        web.post("/api/create", create_room),
        web.get("/ws/{code}", ws_handler),
    ])
    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    web.run_app(make_app(), host=a.host, port=a.port)
