# -*- coding: utf-8 -*-
import logging
import statistics
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import Dict, List, Optional
import os
import sys
import platform

import requests
import discord
from discord.ext import tasks
from tinydb import TinyDB, Query
from tinydb.table import Table

# Use winsound for alert sounds on Windows
if sys.platform == "win32":
    import winsound

# ==============================================================================
# --- ⚙️ CONFIGURATION ---
# ==============================================================================
TORN_API_KEY = os.environ.get("TORN_API_KEY", "")  # 16-character key from torn.com/preferences.php#tab=api
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
DISCORD_CHANNEL_ID = int(os.environ.get("DISCORD_CHANNEL_ID", "0"))  # channel the bot posts alerts to

# Profit alert thresholds (net of tax)
STOCK_PROFIT_ALERT_THRESHOLD_NET = 3_000_000
PORTFOLIO_PROFIT_ALERT_THRESHOLD_NET = 50_000_000  # e.g., 50M portfolio profit

SALE_TAX_RATE = 0.001  # 0.1% Torn sale tax

UPDATE_INTERVAL_SECONDS = 5
DATABASE_PATH = "torn_stock_data.json"
# ==============================================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


class StockDatabase:
    """TinyDB-based persistence for stock data, alerts, and portfolio snapshots."""

    def __init__(self, db_path: str = DATABASE_PATH):
        self.db = TinyDB(db_path)
        self.price_history: Table = self.db.table("price_history")
        self.alert_history: Table = self.db.table("alert_history")
        self.portfolio_snapshots: Table = self.db.table("portfolio_snapshots")
        self.stock_query = Query()

    # --- Price History ---
    def save_price(self, stock_id: str, stock_name: str, price: float) -> None:
        """Save a price point for a stock."""
        self.price_history.insert({
            "stock_id": stock_id,
            "stock_name": stock_name,
            "price": price,
            "timestamp": datetime.now().isoformat()
        })

    def get_price_history(self, stock_id: str, limit: Optional[int] = None) -> List[Dict]:
        """Get price history for a stock, optionally limited to recent entries."""
        results = self.price_history.search(self.stock_query.stock_id == stock_id)
        results.sort(key=lambda x: x["timestamp"], reverse=True)
        if limit:
            results = results[:limit]
        return results

    def get_all_prices_since(self, hours: int = 24) -> List[Dict]:
        """Get all price records from the last N hours."""
        cutoff = datetime.now().timestamp() - (hours * 3600)
        results = self.price_history.all()
        return [r for r in results if datetime.fromisoformat(r["timestamp"]).timestamp() > cutoff]

    # --- Alert History ---
    def save_alert(self, alert_type: str, stock_id: Optional[str], stock_name: Optional[str],
                   profit: float, details: Dict) -> None:
        """Record an alert that was triggered."""
        self.alert_history.insert({
            "alert_type": alert_type,  # "stock" or "portfolio"
            "stock_id": stock_id,
            "stock_name": stock_name,
            "profit": profit,
            "details": details,
            "timestamp": datetime.now().isoformat()
        })

    def get_alert_history(self, limit: int = 50) -> List[Dict]:
        """Get recent alert history."""
        results = self.alert_history.all()
        results.sort(key=lambda x: x["timestamp"], reverse=True)
        return results[:limit]

    def get_alerts_for_stock(self, stock_id: str) -> List[Dict]:
        """Get all alerts for a specific stock."""
        return self.alert_history.search(self.stock_query.stock_id == stock_id)

    # --- Portfolio Snapshots ---
    def save_portfolio_snapshot(self, total_investment: float, total_value: float,
                                 total_profit: float, holdings: List[Dict]) -> None:
        """Save a snapshot of the entire portfolio."""
        self.portfolio_snapshots.insert({
            "total_investment": total_investment,
            "total_value": total_value,
            "total_profit": total_profit,
            "profit_percent": ((total_value - total_investment) / total_investment * 100) if total_investment else 0,
            "holdings_count": len(holdings),
            "holdings": holdings,
            "timestamp": datetime.now().isoformat()
        })

    def get_portfolio_history(self, limit: int = 100) -> List[Dict]:
        """Get portfolio snapshot history."""
        results = self.portfolio_snapshots.all()
        results.sort(key=lambda x: x["timestamp"], reverse=True)
        return results[:limit]

    def get_portfolio_performance(self, days: int = 7) -> Dict:
        """Calculate portfolio performance over the last N days."""
        cutoff = datetime.now().timestamp() - (days * 24 * 3600)
        snapshots = [s for s in self.portfolio_snapshots.all()
                     if datetime.fromisoformat(s["timestamp"]).timestamp() > cutoff]

        if not snapshots:
            return {"error": "No data available for the specified period"}

        snapshots.sort(key=lambda x: x["timestamp"])
        oldest = snapshots[0]
        newest = snapshots[-1]

        return {
            "period_days": days,
            "start_value": oldest["total_value"],
            "end_value": newest["total_value"],
            "value_change": newest["total_value"] - oldest["total_value"],
            "start_profit": oldest["total_profit"],
            "end_profit": newest["total_profit"],
            "profit_change": newest["total_profit"] - oldest["total_profit"],
            "snapshots_count": len(snapshots)
        }

    # --- Cleanup ---
    def cleanup_old_prices(self, days: int = 30) -> int:
        """Remove price history older than N days to prevent database bloat."""
        cutoff = datetime.now().timestamp() - (days * 24 * 3600)
        removed = self.price_history.remove(
            lambda r: datetime.fromisoformat(r["timestamp"]).timestamp() < cutoff
        )
        return len(removed) if removed else 0

    def close(self) -> None:
        """Close the database connection."""
        self.db.close()


class TechnicalAnalysis:
    """Technical analysis using persisted historical price data."""

    def __init__(self, database: StockDatabase):
        self.db = database

    def _get_prices(self, stock_id: str, limit: Optional[int] = None) -> List[float]:
        """Get price list for a stock (oldest to newest)."""
        history = self.db.get_price_history(stock_id, limit)
        history.sort(key=lambda x: x["timestamp"])  # oldest first
        return [h["price"] for h in history]

    # --- Simple Moving Average ---
    def calculate_sma(self, stock_id: str, period: int) -> Optional[float]:
        """Calculate Simple Moving Average for the last N data points."""
        prices = self._get_prices(stock_id)
        if len(prices) < period:
            return None
        return statistics.mean(prices[-period:])

    def get_sma_signal(self, stock_id: str, short_period: int = 10, long_period: int = 30) -> Dict:
        """
        Get SMA crossover signal.
        Returns bullish when short SMA > long SMA, bearish otherwise.
        """
        prices = self._get_prices(stock_id)
        if len(prices) < long_period:
            return {"signal": "insufficient_data", "data_points": len(prices), "required": long_period}

        short_sma = statistics.mean(prices[-short_period:])
        long_sma = statistics.mean(prices[-long_period:])
        current_price = prices[-1]

        if short_sma > long_sma:
            signal = "bullish"
            strength = (short_sma - long_sma) / long_sma * 100
        else:
            signal = "bearish"
            strength = (long_sma - short_sma) / long_sma * 100

        return {
            "signal": signal,
            "short_sma": short_sma,
            "long_sma": long_sma,
            "current_price": current_price,
            "strength": round(strength, 2),
            "price_vs_short": "above" if current_price > short_sma else "below",
            "price_vs_long": "above" if current_price > long_sma else "below"
        }

    # --- Relative Strength Index ---
    def calculate_rsi(self, stock_id: str, period: int = 14) -> Optional[Dict]:
        """
        Calculate RSI (Relative Strength Index).
        RSI > 70 = overbought (consider selling)
        RSI < 30 = oversold (consider buying)
        """
        prices = self._get_prices(stock_id)
        if len(prices) < period + 1:
            return None

        # Calculate price changes
        changes = [prices[i] - prices[i-1] for i in range(1, len(prices))]
        recent_changes = changes[-(period):]

        gains = [c for c in recent_changes if c > 0]
        losses = [-c for c in recent_changes if c < 0]

        avg_gain = statistics.mean(gains) if gains else 0
        avg_loss = statistics.mean(losses) if losses else 0

        if avg_loss == 0:
            rsi = 100.0
        else:
            rs = avg_gain / avg_loss
            rsi = 100 - (100 / (1 + rs))

        # Determine signal
        if rsi >= 70:
            signal = "overbought"
            recommendation = "Consider selling - price may be overextended"
        elif rsi <= 30:
            signal = "oversold"
            recommendation = "Consider buying - price may be undervalued"
        elif rsi >= 60:
            signal = "bullish"
            recommendation = "Upward momentum"
        elif rsi <= 40:
            signal = "bearish"
            recommendation = "Downward momentum"
        else:
            signal = "neutral"
            recommendation = "No clear direction"

        return {
            "rsi": round(rsi, 2),
            "signal": signal,
            "recommendation": recommendation,
            "period": period
        }

    # --- Historical Percentile ---
    def calculate_percentile(self, stock_id: str, current_price: Optional[float] = None) -> Optional[Dict]:
        """
        Calculate where current price sits in historical distribution.
        90th percentile = price is higher than 90% of historical prices.
        """
        prices = self._get_prices(stock_id)
        if len(prices) < 10:
            return None

        if current_price is None:
            current_price = prices[-1]

        # Count how many historical prices are below current
        below_count = sum(1 for p in prices if p < current_price)
        percentile = (below_count / len(prices)) * 100

        # Determine signal
        if percentile >= 90:
            signal = "very_high"
            recommendation = "Price near historical highs - caution advised"
        elif percentile >= 70:
            signal = "high"
            recommendation = "Price above average - consider taking profits"
        elif percentile <= 10:
            signal = "very_low"
            recommendation = "Price near historical lows - potential opportunity"
        elif percentile <= 30:
            signal = "low"
            recommendation = "Price below average - may be undervalued"
        else:
            signal = "normal"
            recommendation = "Price in normal range"

        return {
            "percentile": round(percentile, 1),
            "signal": signal,
            "recommendation": recommendation,
            "current_price": current_price,
            "data_points": len(prices),
            "min_price": min(prices),
            "max_price": max(prices),
            "median_price": statistics.median(prices)
        }

    # --- Support and Resistance ---
    def calculate_support_resistance(self, stock_id: str, num_levels: int = 3) -> Optional[Dict]:
        """
        Identify support (floor) and resistance (ceiling) levels.
        Uses historical price clustering to find significant levels.
        """
        prices = self._get_prices(stock_id)
        if len(prices) < 20:
            return None

        current_price = prices[-1]
        min_price = min(prices)
        max_price = max(prices)
        price_range = max_price - min_price

        if price_range == 0:
            return None

        # Divide price range into buckets and count occurrences
        num_buckets = 20
        bucket_size = price_range / num_buckets
        buckets = defaultdict(int)

        for p in prices:
            bucket_idx = int((p - min_price) / bucket_size)
            bucket_idx = min(bucket_idx, num_buckets - 1)
            buckets[bucket_idx] += 1

        # Find most common price levels (high activity = support/resistance)
        sorted_buckets = sorted(buckets.items(), key=lambda x: x[1], reverse=True)
        significant_levels = []

        for bucket_idx, count in sorted_buckets[:num_levels * 2]:
            level_price = min_price + (bucket_idx + 0.5) * bucket_size
            significant_levels.append(level_price)

        # Separate into support (below current) and resistance (above current)
        support_levels = sorted([l for l in significant_levels if l < current_price], reverse=True)
        resistance_levels = sorted([l for l in significant_levels if l > current_price])

        # Find nearest support and resistance
        nearest_support = support_levels[0] if support_levels else min_price
        nearest_resistance = resistance_levels[0] if resistance_levels else max_price

        # Calculate distance percentages
        support_distance = ((current_price - nearest_support) / current_price) * 100
        resistance_distance = ((nearest_resistance - current_price) / current_price) * 100

        return {
            "current_price": current_price,
            "nearest_support": round(nearest_support, 2),
            "nearest_resistance": round(nearest_resistance, 2),
            "support_distance_pct": round(support_distance, 2),
            "resistance_distance_pct": round(resistance_distance, 2),
            "all_support_levels": [round(l, 2) for l in support_levels[:num_levels]],
            "all_resistance_levels": [round(l, 2) for l in resistance_levels[:num_levels]],
            "historical_low": round(min_price, 2),
            "historical_high": round(max_price, 2)
        }

    # --- Combined Analysis ---
    def get_full_analysis(self, stock_id: str, stock_name: str = "") -> Dict:
        """Get comprehensive technical analysis for a stock."""
        sma = self.get_sma_signal(stock_id)
        rsi = self.calculate_rsi(stock_id)
        percentile = self.calculate_percentile(stock_id)
        support_resistance = self.calculate_support_resistance(stock_id)

        # Generate overall recommendation
        signals = []
        if sma and sma.get("signal") not in ["insufficient_data"]:
            signals.append(("SMA", sma["signal"]))
        if rsi:
            signals.append(("RSI", rsi["signal"]))
        if percentile:
            signals.append(("Percentile", percentile["signal"]))

        # Count bullish vs bearish signals
        bullish_signals = ["bullish", "oversold", "low", "very_low"]
        bearish_signals = ["bearish", "overbought", "high", "very_high"]

        bullish_count = sum(1 for _, sig in signals if sig in bullish_signals)
        bearish_count = sum(1 for _, sig in signals if sig in bearish_signals)

        if bullish_count > bearish_count:
            overall = "BULLISH"
            recommendation = "Indicators suggest potential upside"
        elif bearish_count > bullish_count:
            overall = "BEARISH"
            recommendation = "Indicators suggest caution"
        else:
            overall = "NEUTRAL"
            recommendation = "Mixed signals - no clear direction"

        return {
            "stock_id": stock_id,
            "stock_name": stock_name,
            "overall_signal": overall,
            "recommendation": recommendation,
            "bullish_indicators": bullish_count,
            "bearish_indicators": bearish_count,
            "sma": sma,
            "rsi": rsi,
            "percentile": percentile,
            "support_resistance": support_resistance
        }


def play_alert_sound():
    if sys.platform == "win32":
        winsound.Beep(1000, 700)
    else:
        print("\a")  # Bell character on non-windows

def profit_color(profit: float):
    if profit > 0:
        return discord.Color.green()
    elif profit < 0:
        return discord.Color.red()
    else:
        return discord.Color.blue()


class TornAPIClient:
    BASE_URL = "https://api.torn.com"

    def __init__(self, api_key: str):
        if not api_key or len(api_key) != 16:
            raise ValueError("Invalid Torn API key configuration.")
        self.api_key = api_key

    def _make_request(self, endpoint: str, selections: str) -> Dict:
        url = f"{self.BASE_URL}/{endpoint}?selections={selections}&key={self.api_key}"
        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            data = response.json()
            if "error" in data:
                code = data["error"]["code"]
                msg = data["error"]["error"]
                if code in [2, 5]:
                    raise ConnectionError(f"Torn API Error [{code}]: {msg}")
                elif code == 16:
                    raise ConnectionError(f"Torn API Error [{code}]: {msg} Insufficient access level.")
                else:
                    raise ConnectionError(f"API Error [{code}]: {msg}")
            return data
        except requests.exceptions.RequestException as e:
            raise ConnectionError(f"Network error: {e}")

    def get_user_stocks(self) -> Dict:
        return self._make_request("user", "stocks")

    def get_torn_stocks(self) -> Dict:
        return self._make_request("torn", "stocks")


class TornStockBot(discord.Client):
    def __init__(self, torn_client: TornAPIClient, stock_threshold_net: int, portfolio_threshold_net: int,
                 sale_tax_rate: float, channel_id: int, database: StockDatabase):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)

        self.torn_client = torn_client
        self.stock_threshold_net = stock_threshold_net
        self.portfolio_threshold_net = portfolio_threshold_net
        self.sale_tax_rate = sale_tax_rate
        self.channel_id = channel_id
        self.db = database
        self.technical = TechnicalAnalysis(database)

        self.history = defaultdict(lambda: deque(maxlen=60))
        self.stock_names = {}
        self.alerted_stocks = set()
        self.alerted_portfolio = False
        self.first_run = True
        self.cycle_count = 0
        self.snapshot_cycle = 0  # For periodic portfolio snapshots

    async def on_ready(self):
        logging.info(f"Discord bot logged in as {self.user}")
        logging.info("Starting Torn Stock Monitoring...")
        self.check_stocks.start()

    def _analyze_trends_and_volatility(self) -> Dict:
        analysis = {}
        for sid, prices in self.history.items():
            if len(prices) < 20:
                continue
            prices_list = list(prices)
            short_avg = statistics.mean(prices_list[-10:])
            long_avg = statistics.mean(prices_list)
            trend = "Upward 📈" if short_avg > long_avg else "Downward 📉"
            mean_price = statistics.mean(prices_list)
            std_dev = statistics.stdev(prices_list)
            volatility = std_dev / mean_price if mean_price > 0 else 0
            analysis[sid] = {"trend": trend, "volatility": volatility}
        return analysis

    def _find_recovery_candidate(self, analysis: Dict) -> str:
        downs = [(sid, a["volatility"]) for sid, a in analysis.items() if a["trend"] == "Downward 📉"]
        if not downs:
            return "No clear recovery candidates found at this moment."
        best = min(downs, key=lambda x: x[1])[0]
        name = self.stock_names.get(best, f"Stock {best}")
        return f"Recovery Candidate: **{name}** might soon rebound."

    def _get_technical_recommendation(self, stock_id: str, stock_name: str) -> str:
        """Generate technical analysis recommendation for a stock."""
        analysis = self.technical.get_full_analysis(stock_id, stock_name)

        lines = [f"**{analysis['overall_signal']}** - {analysis['recommendation']}"]

        # RSI info
        if analysis["rsi"]:
            rsi = analysis["rsi"]
            lines.append(f"RSI: {rsi['rsi']} ({rsi['signal']})")

        # Percentile info
        if analysis["percentile"]:
            pct = analysis["percentile"]
            lines.append(f"Price Percentile: {pct['percentile']}% of history")

        # Support/Resistance
        if analysis["support_resistance"]:
            sr = analysis["support_resistance"]
            lines.append(f"Support: ${sr['nearest_support']:,.2f} | Resistance: ${sr['nearest_resistance']:,.2f}")

        return "\n".join(lines)

    def _get_best_opportunities(self, portfolio_sids: List[str]) -> str:
        """Find best buy/sell opportunities from portfolio using technical analysis."""
        opportunities = []

        for sid in portfolio_sids:
            if sid not in self.stock_names:
                continue
            analysis = self.technical.get_full_analysis(sid, self.stock_names[sid])

            # Score based on indicators
            score = 0
            if analysis["rsi"] and analysis["rsi"]["signal"] == "oversold":
                score += 2
            if analysis["rsi"] and analysis["rsi"]["signal"] == "overbought":
                score -= 2
            if analysis["percentile"] and analysis["percentile"]["percentile"] < 30:
                score += 1
            if analysis["percentile"] and analysis["percentile"]["percentile"] > 70:
                score -= 1
            if analysis["sma"] and analysis["sma"].get("signal") == "bullish":
                score += 1
            if analysis["sma"] and analysis["sma"].get("signal") == "bearish":
                score -= 1

            opportunities.append({
                "sid": sid,
                "name": self.stock_names[sid],
                "score": score,
                "signal": analysis["overall_signal"]
            })

        # Sort by score
        opportunities.sort(key=lambda x: x["score"], reverse=True)

        lines = []
        if opportunities:
            best = opportunities[0]
            worst = opportunities[-1]

            if best["score"] > 0:
                lines.append(f"Best opportunity: **{best['name']}** ({best['signal']})")
            if worst["score"] < 0:
                lines.append(f"Consider selling: **{worst['name']}** ({worst['signal']})")

        return "\n".join(lines) if lines else "No strong signals at this time."

    def _create_portfolio_embed(self, portfolio_data: Dict) -> discord.Embed:
        if not portfolio_data:
            return discord.Embed(title="📊 Portfolio", description="No stocks currently held.", color=discord.Color.blue())
        total_investment = 0
        total_current_value = 0

        embed = discord.Embed(title="📊 Current Portfolio", color=discord.Color.blue(), timestamp=discord.utils.utcnow())

        holdings_list = []
        portfolio_sids = []
        for sid, details in portfolio_data.items():
            shares = details.get("total_shares", 0)
            if not shares or sid not in self.history:
                continue
            portfolio_sids.append(sid)
            current_price = self.history[sid][-1]
            txs = details.get("transactions", {})
            cost = sum(tx.get("shares", 0) * tx.get("bought_price", 0) for tx in txs.values())
            avg = cost / shares if shares > 0 else 0
            profit = (current_price - avg) * shares

            # Get technical signal for this stock
            analysis = self.technical.get_full_analysis(sid)
            signal_emoji = "🟢" if analysis["overall_signal"] == "BULLISH" else "🔴" if analysis["overall_signal"] == "BEARISH" else "🟡"

            holdings_list.append({
                'sid': sid,
                'stock_name': self.stock_names.get(sid, f"Stock {sid}"),
                'shares': shares,
                'avg_price': avg,
                'current_price': current_price,
                'profit': profit,
                'signal': analysis["overall_signal"],
                'signal_emoji': signal_emoji
            })
            total_investment += cost
            total_current_value += current_price * shares

        holdings_list.sort(key=lambda x: x['profit'], reverse=True)
        for holding in holdings_list[:10]:
            profit_sign = "+" if holding['profit'] >= 0 else ""
            embed.add_field(
                name=f"{holding['signal_emoji']} {holding['stock_name']}",
                value=(f"**Shares:** {holding['shares']:,}\n"
                       f"**Avg Price:** ${holding['avg_price']:,.2f}\n"
                       f"**Current:** ${holding['current_price']:,.2f}\n"
                       f"**P/L:** {profit_sign}${holding['profit']:,.0f}\n"
                       f"**Signal:** {holding['signal']}"),
                inline=True
            )

        total_profit = total_current_value - total_investment
        total_profit_percent = ((total_current_value - total_investment) / total_investment * 100) if total_investment else 0
        profit_sign = "+" if total_profit >= 0 else ""
        summary_color = profit_color(total_profit)
        embed.color = summary_color
        embed.add_field(
            name="💼 Portfolio Summary",
            value=(f"**Investment:** ${total_investment:,.0f}\n"
                   f"**Current Value:** ${total_current_value:,.0f}\n"
                   f"**Total P/L:** {profit_sign}${total_profit:,.0f} ({profit_sign}{total_profit_percent:.2f}%)"),
            inline=False
        )

        # Add technical analysis opportunities
        opportunities = self._get_best_opportunities(portfolio_sids)
        if opportunities:
            embed.add_field(
                name="📈 Technical Signals",
                value=opportunities,
                inline=False
            )

        return embed

    @tasks.loop(seconds=UPDATE_INTERVAL_SECONDS)
    async def check_stocks(self):
        try:
            channel = self.get_channel(self.channel_id)
            if not channel:
                logging.error(f"Channel not found (ID {self.channel_id})")
                return

            torn_data = self.torn_client.get_torn_stocks()
            user_data = self.torn_client.get_user_stocks()

            all_stocks = torn_data.get("stocks", {})
            portfolio = user_data.get("stocks", {})

            for sid, stock in all_stocks.items():
                if "current_price" in stock:
                    price = stock["current_price"]
                    stock_name = stock.get("acronym", stock.get("name", f"Stock {sid}"))
                    self.history[sid].append(price)
                    self.stock_names[sid] = stock_name
                    # Persist price to database
                    self.db.save_price(sid, stock_name, price)

            analysis = self._analyze_trends_and_volatility()

            # Display portfolio periodically
            if self.first_run or self.cycle_count >= 12:
                embed = self._create_portfolio_embed(portfolio)
                await channel.send(embed=embed)
                self.first_run = False
                self.cycle_count = 0
            self.cycle_count += 1

            # --- INDIVIDUAL STOCK ALERTS ---
            for sid, details in portfolio.items():
                shares = details.get("total_shares", 0)
                if not shares or sid not in self.history or not self.history[sid]:
                    continue

                current_price = self.history[sid][-1]
                txs = details.get("transactions", {})
                cost = sum(tx.get("shares", 0) * tx.get("bought_price", 0) for tx in txs.values())
                avg_price = cost / shares if shares > 0 else 0
                gross_profit = (current_price - avg_price) * shares

                sale_tax = current_price * shares * self.sale_tax_rate
                net_profit = gross_profit - sale_tax

                stock_name = self.stock_names.get(sid, f"Stock {sid}")

                if net_profit >= self.stock_threshold_net and sid not in self.alerted_stocks:
                    logging.info(f"STOCK ALERT: {stock_name} | Net Profit: ${net_profit:,.0f}")

                    # Get technical analysis for this stock
                    tech_recommendation = self._get_technical_recommendation(sid, stock_name)
                    recovery_candidate = self._find_recovery_candidate(analysis)

                    alert_embed = discord.Embed(
                        title=f"🚨 INDIVIDUAL PROFIT ALERT: {stock_name} 🚨",
                        description=f"**{stock_name}** has reached over ${self.stock_threshold_net:,.0f} profit *after tax!*",
                        color=discord.Color.gold(),
                        timestamp=discord.utils.utcnow()
                    )
                    alert_embed.add_field(name="Gross Profit", value=f"${gross_profit:,.0f}", inline=True)
                    alert_embed.add_field(name=f"Tax ({self.sale_tax_rate*100:.2f}%)", value=f"-${sale_tax:,.0f}", inline=True)
                    alert_embed.add_field(name="Net Profit", value=f"${net_profit:,.0f}", inline=True)
                    alert_embed.add_field(name="Shares", value=f"{shares:,}", inline=True)
                    alert_embed.add_field(name="Current Price", value=f"${current_price:,.2f}", inline=True)
                    alert_embed.add_field(name="📊 Technical Analysis", value=tech_recommendation, inline=False)
                    alert_embed.add_field(name="💡 Next Move", value=recovery_candidate, inline=False)

                    await channel.send(content="@everyone", embed=alert_embed)
                    play_alert_sound()
                    self.alerted_stocks.add(sid)

                    # Persist alert to database
                    self.db.save_alert(
                        alert_type="stock",
                        stock_id=sid,
                        stock_name=stock_name,
                        profit=net_profit,
                        details={
                            "gross_profit": gross_profit,
                            "sale_tax": sale_tax,
                            "shares": shares,
                            "current_price": current_price,
                            "avg_price": avg_price
                        }
                    )

                elif net_profit < self.stock_threshold_net and sid in self.alerted_stocks:
                    logging.info(f"STOCK ALERT RESET: {stock_name} below threshold.")
                    self.alerted_stocks.remove(sid)

            # --- TOTAL PORTFOLIO ALERTS ---
            total_investment = 0
            total_current_value = 0
            for sid, details in portfolio.items():
                shares = details.get("total_shares", 0)
                if not shares or sid not in self.history or not self.history[sid]:
                    continue
                current_price = self.history[sid][-1]
                txs = details.get("transactions", {})
                cost = sum(tx.get("shares", 0) * tx.get("bought_price", 0) for tx in txs.values())
                total_investment += cost
                total_current_value += current_price * shares

            total_profit = total_current_value - total_investment
            total_sale_tax = 0
            for sid, details in portfolio.items():
                shares = details.get("total_shares", 0)
                if not shares or sid not in self.history or not self.history[sid]:
                    continue
                current_price = self.history[sid][-1]
                total_sale_tax += current_price * shares * self.sale_tax_rate
            total_net_profit = total_profit - total_sale_tax

            if total_net_profit >= self.portfolio_threshold_net and not self.alerted_portfolio:
                logging.info(f"PORTFOLIO ALERT: Total net profit ${total_net_profit:,.0f}")

                portfolio_embed = discord.Embed(
                    title="🚨 PORTFOLIO PROFIT ALERT! 🚨",
                    description=f"Your total portfolio profit after tax has reached over ${self.portfolio_threshold_net:,.0f}!",
                    color=discord.Color.dark_gold(),
                    timestamp=discord.utils.utcnow()
                )
                portfolio_embed.add_field(name="Gross Portfolio Profit", value=f"${total_profit:,.0f}", inline=True)
                portfolio_embed.add_field(name=f"Total Tax ({self.sale_tax_rate*100:.2f}%)", value=f"-${total_sale_tax:,.0f}", inline=True)
                portfolio_embed.add_field(name="Net Portfolio Profit", value=f"${total_net_profit:,.0f}", inline=True)
                await channel.send(content="@everyone", embed=portfolio_embed)
                play_alert_sound()
                self.alerted_portfolio = True

                # Persist portfolio alert to database
                self.db.save_alert(
                    alert_type="portfolio",
                    stock_id=None,
                    stock_name=None,
                    profit=total_net_profit,
                    details={
                        "gross_profit": total_profit,
                        "total_sale_tax": total_sale_tax,
                        "total_investment": total_investment,
                        "total_current_value": total_current_value
                    }
                )

            elif total_net_profit < self.portfolio_threshold_net and self.alerted_portfolio:
                logging.info("Portfolio profit dropped below threshold, resetting alert.")
                self.alerted_portfolio = False

            # --- PERIODIC PORTFOLIO SNAPSHOTS ---
            # Save snapshot every 60 cycles (~5 minutes at 5-second intervals)
            self.snapshot_cycle += 1
            if self.snapshot_cycle >= 60:
                holdings_data = []
                for sid, details in portfolio.items():
                    shares = details.get("total_shares", 0)
                    if not shares or sid not in self.history or not self.history[sid]:
                        continue
                    current_price = self.history[sid][-1]
                    txs = details.get("transactions", {})
                    cost = sum(tx.get("shares", 0) * tx.get("bought_price", 0) for tx in txs.values())
                    avg_price = cost / shares if shares > 0 else 0
                    holdings_data.append({
                        "stock_id": sid,
                        "stock_name": self.stock_names.get(sid, f"Stock {sid}"),
                        "shares": shares,
                        "avg_price": avg_price,
                        "current_price": current_price,
                        "value": current_price * shares,
                        "profit": (current_price - avg_price) * shares
                    })

                self.db.save_portfolio_snapshot(
                    total_investment=total_investment,
                    total_value=total_current_value,
                    total_profit=total_profit,
                    holdings=holdings_data
                )
                logging.info(f"Portfolio snapshot saved. Value: ${total_current_value:,.0f}")
                self.snapshot_cycle = 0

                # Cleanup old price data periodically (every snapshot)
                removed = self.db.cleanup_old_prices(days=30)
                if removed:
                    logging.info(f"Cleaned up {removed} old price records")

        except ConnectionError as e:
            logging.error(f"API connection error: {e}")
            try:
                channel = self.get_channel(self.channel_id)
                if channel:
                    await channel.send(f"⚠️ API Error: {e}")
            except Exception:
                pass
        except Exception as e:
            logging.error(f"Unexpected error: {e}")

    @check_stocks.before_loop
    async def before_check_stocks(self):
        await self.wait_until_ready()


def main():
    if not DISCORD_CHANNEL_ID:
        print("ERROR: set TORN_API_KEY, DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID as environment variables.")
        return

    # Initialize database
    database = StockDatabase(DATABASE_PATH)
    logging.info(f"Database initialized at {DATABASE_PATH}")

    torn_client = TornAPIClient(TORN_API_KEY)
    bot = TornStockBot(
        torn_client=torn_client,
        stock_threshold_net=STOCK_PROFIT_ALERT_THRESHOLD_NET,
        portfolio_threshold_net=PORTFOLIO_PROFIT_ALERT_THRESHOLD_NET,
        sale_tax_rate=SALE_TAX_RATE,
        channel_id=DISCORD_CHANNEL_ID,
        database=database
    )

    try:
        bot.run(DISCORD_BOT_TOKEN)
    finally:
        database.close()
        logging.info("Database connection closed")


if __name__ == "__main__":
    main()
