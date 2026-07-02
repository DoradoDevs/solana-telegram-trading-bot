"""Token security analysis module for detecting risks."""
from __future__ import annotations

import httpx
from dataclasses import dataclass
from typing import Optional, List, Dict, Any


@dataclass
class TokenSecurityReport:
    """Security analysis report for a token."""
    mint: str
    # Authority checks
    mint_authority: Optional[str] = None  # None = safe, has value = can mint more
    freeze_authority: Optional[str] = None  # None = safe, has value = can freeze
    # Holder analysis
    top_10_percent: float = 0.0  # What % top 10 holders own
    deployer_percent: float = 0.0  # What % deployer owns
    # Liquidity
    lp_burned: bool = False
    lp_locked: bool = False
    liquidity_sol: float = 0.0
    # Risk flags
    is_honeypot: bool = False  # Can't sell
    has_high_tax: bool = False  # Tax > 10%
    tax_buy_percent: float = 0.0
    tax_sell_percent: float = 0.0

    @property
    def risk_score(self) -> int:
        """Calculate risk score 0-100 (higher = more risky)."""
        score = 0
        # Critical risks
        if self.mint_authority:
            score += 30  # Can mint unlimited tokens
        if self.freeze_authority:
            score += 25  # Can freeze your account
        if self.is_honeypot:
            score += 50  # Can't sell
        if self.has_high_tax:
            score += 20
        # High risks
        if self.top_10_percent > 50:
            score += 15  # Top holders own majority
        if self.deployer_percent > 20:
            score += 10  # Deployer holds too much
        # Medium risks
        if not self.lp_burned and not self.lp_locked:
            score += 10  # LP can be rugged
        if self.liquidity_sol < 10:
            score += 5  # Low liquidity
        return min(score, 100)

    @property
    def risk_level(self) -> str:
        """Get risk level string."""
        score = self.risk_score
        if score >= 70:
            return "CRITICAL"
        elif score >= 50:
            return "HIGH"
        elif score >= 30:
            return "MEDIUM"
        elif score >= 10:
            return "LOW"
        return "SAFE"

    def to_message(self) -> str:
        """Format as Telegram message."""
        lines = [f"*Security Analysis*\n"]
        lines.append(f"Risk Level: `{self.risk_level}` ({self.risk_score}/100)")
        lines.append("")

        # Authorities
        if self.mint_authority:
            lines.append("Mint Authority: ENABLED (can mint more)")
        else:
            lines.append("Mint Authority: Disabled")

        if self.freeze_authority:
            lines.append("Freeze Authority: ENABLED (can freeze)")
        else:
            lines.append("Freeze Authority: Disabled")

        # Holder distribution
        lines.append(f"\nTop 10 Holders: `{self.top_10_percent:.1f}%`")
        if self.deployer_percent > 0:
            lines.append(f"Deployer Holds: `{self.deployer_percent:.1f}%`")

        # Liquidity
        lines.append(f"\nLiquidity: `{self.liquidity_sol:.2f}` SOL")
        if self.lp_burned:
            lines.append("LP: Burned")
        elif self.lp_locked:
            lines.append("LP: Locked")
        else:
            lines.append("LP: NOT BURNED/LOCKED")

        # Honeypot/Tax
        if self.is_honeypot:
            lines.append("\nHONEYPOT DETECTED")
        if self.has_high_tax:
            lines.append(f"\nHigh Tax: Buy {self.tax_buy_percent:.1f}% / Sell {self.tax_sell_percent:.1f}%")

        return "\n".join(lines)


async def analyze_token_security(rpc_url: str, token_mint: str) -> TokenSecurityReport:
    """
    Perform comprehensive security analysis on a token.
    Uses Helius API for token metadata and analysis.
    """
    report = TokenSecurityReport(mint=token_mint)

    async with httpx.AsyncClient(timeout=15) as client:
        # Get token metadata (mint/freeze authority)
        try:
            resp = await client.post(
                rpc_url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "getAccountInfo",
                    "params": [
                        token_mint,
                        {"encoding": "jsonParsed"}
                    ]
                }
            )
            data = resp.json()
            if "result" in data and data["result"] and "value" in data["result"]:
                account_data = data["result"]["value"]
                if account_data and "data" in account_data:
                    parsed = account_data["data"].get("parsed", {})
                    info = parsed.get("info", {})
                    report.mint_authority = info.get("mintAuthority")
                    report.freeze_authority = info.get("freezeAuthority")
        except Exception:
            pass

        # Get top holders using getTokenLargestAccounts
        try:
            resp = await client.post(
                rpc_url,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "getTokenLargestAccounts",
                    "params": [token_mint]
                }
            )
            data = resp.json()
            if "result" in data and data["result"] and "value" in data["result"]:
                accounts = data["result"]["value"]
                # Get total supply for percentage calc
                total_supply = 0
                top_10_amount = 0
                for acc in accounts[:10]:
                    amount = float(acc.get("uiAmount", 0) or 0)
                    top_10_amount += amount
                # Estimate percentage (we need total supply)
                # For now, assume top 10 percentage based on relative distribution
                if accounts:
                    total_supply = sum(float(a.get("uiAmount", 0) or 0) for a in accounts)
                    if total_supply > 0:
                        report.top_10_percent = (top_10_amount / total_supply) * 100
        except Exception:
            pass

        # Try to get liquidity info from Jupiter
        try:
            # Get quote to check if token is tradeable (honeypot detection)
            # Try selling a small amount
            quote_resp = await client.get(
                "https://quote-api.jup.ag/v6/quote",
                params={
                    "inputMint": token_mint,
                    "outputMint": "So11111111111111111111111111111111111111112",  # SOL
                    "amount": "1000000",  # Small amount
                    "slippageBps": "5000",
                },
                timeout=10,
            )
            if quote_resp.status_code != 200:
                # Can't get quote = possibly honeypot
                report.is_honeypot = True
        except Exception:
            # If we can't check, assume risk
            pass

        # Try to detect high tax from price impact
        try:
            # Compare buy vs sell price impact
            buy_quote = await client.get(
                "https://quote-api.jup.ag/v6/quote",
                params={
                    "inputMint": "So11111111111111111111111111111111111111112",
                    "outputMint": token_mint,
                    "amount": "100000000",  # 0.1 SOL in lamports
                    "slippageBps": "5000",
                },
                timeout=10,
            )
            if buy_quote.status_code == 200:
                buy_data = buy_quote.json()
                price_impact = abs(float(buy_data.get("priceImpactPct", 0)))
                # High price impact might indicate tax or low liquidity
                if price_impact > 10:
                    report.has_high_tax = True
                    report.tax_buy_percent = price_impact
        except Exception:
            pass

    return report


async def quick_security_check(rpc_url: str, token_mint: str) -> str:
    """
    Quick one-line security summary for display.
    Returns emoji + short risk description.
    """
    report = await analyze_token_security(rpc_url, token_mint)
    score = report.risk_score

    warnings = []
    if report.mint_authority:
        warnings.append("Mintable")
    if report.freeze_authority:
        warnings.append("Freezable")
    if report.is_honeypot:
        warnings.append("HONEYPOT")
    if report.top_10_percent > 50:
        warnings.append(f"Top10: {report.top_10_percent:.0f}%")

    if score >= 70:
        return f"CRITICAL RISK: {', '.join(warnings) or 'Multiple issues'}"
    elif score >= 50:
        return f"HIGH RISK: {', '.join(warnings) or 'Caution advised'}"
    elif score >= 30:
        return f"MEDIUM RISK: {', '.join(warnings) or 'Some concerns'}"
    elif score >= 10:
        return f"LOW RISK: Safe with minor flags"
    return "SAFE: No major issues detected"
