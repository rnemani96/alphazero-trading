"""Propose candidate trading rules; live registration and promotion stay manual."""

import json
from datetime import datetime
from typing import Dict, List
import logging
import numpy as np

logger = logging.getLogger(__name__)


class StrategyGenerator:
    """
    LLM-assisted strategy proposal engine (OpenRouter backend)

    HOW IT WORKS:
    1. Analyzes recent market data and performance
    2. LLM proposes a testable strategy specification
    3. A configured real-data backtester may evaluate the proposal
    4. Any live implementation requires separate review and registration
    """

    def __init__(self, event_bus, config):
        """
        Initialize the Strategy Generator with Universal LLMProvider
        """
        self.event_bus = event_bus
        self.config = config

        from .llm_provider import LLMProvider
        self.llm = LLMProvider.create(config)
        self.client = self.llm.client
        self.model = self.llm.model

        # Optional real-data adapter; without it, proposals remain untested.
        self.backtester = config.get("backtester")

        # State
        self.is_active = True
        self.last_activity = datetime.now().isoformat()
        self.discovered_strategies = []
        self.successful_strategies = []

        logger.info(
            f"Strategy Generator initialized with LLM: [{self.llm.provider.upper()}] "
            f"model='{self.model}' (available={self.llm.is_available()})"
        )

    def discover_strategy(
        self,
        market_context: Dict,
        recent_performance: Dict,
        regime: str
    ) -> Dict:
        """
        Discover a new trading strategy

        Args:
            market_context: Recent market data and patterns
            recent_performance: What's working/not working
            regime: Current market regime

        Returns:
            New strategy with code and backtest results
        """

        logger.info(f"Discovering new strategy for {regime} regime...")

        if not self.client or not self.llm.is_available():
            logger.warning("StrategyGenerator: LLM offline, skipping autonomous strategy discovery")
            return {"error": "LLM offline", "successful": False}

        # Build discovery prompt
        prompt = self._build_discovery_prompt(
            market_context, recent_performance, regime
        )

        # Ask LLM (local or cloud API) to generate strategy
        response = self.client.chat.completions.create(
            model=self.model,
            max_tokens=6000,
            temperature=0.7,  # Higher temperature for creativity
            messages=[
                {
                    "role": "user",
                    "content": prompt
                }
            ]
        )

        strategy_text = response.choices[0].message.content
        
        try:
            # Parse strategy
            strategy = self._parse_strategy(strategy_text)
            
            # Generate Python code
            code = self._generate_strategy_code(strategy)
            strategy['code'] = code
            
            # Backtest it
            logger.info(f"Backtesting discovered strategy: {strategy['name']}")
            backtest_results = self._backtest_strategy(strategy)
            strategy['backtest_results'] = backtest_results
            
            # Evaluate if it's good
            is_successful = (
                backtest_results.get('available', True)
                and self._evaluate_strategy(backtest_results)
            )
            strategy['successful'] = is_successful
            if not backtest_results.get('available', True):
                strategy['status'] = 'NOT_BACKTESTED'
            
            # Store
            self.discovered_strategies.append(strategy)
            
            if is_successful:
                self.successful_strategies.append(strategy)
                logger.info(
                    f"🎉 SUCCESS! New strategy '{strategy['name']}' discovered! "
                    f"Sharpe: {backtest_results['sharpe']:.2f}, "
                    f"Win Rate: {backtest_results['win_rate']:.1%}"
                )
            else:
                logger.info(
                    f"Strategy '{strategy['name']}' didn't meet criteria. "
                    f"Sharpe: {backtest_results.get('sharpe', 0):.2f}"
                )
            
            return strategy
            
        except Exception as e:
            logger.error(f"Failed to discover strategy: {e}")
            return {'error': str(e), 'raw_text': strategy_text}
    
    def _build_discovery_prompt(
        self,
        market_context: Dict,
        recent_performance: Dict,
        regime: str
    ) -> str:
        """Build strategy discovery prompt"""
        
        prompt = f"""You are a quantitative trading strategist tasked with discovering NEW trading strategies.

CURRENT MARKET REGIME: {regime}

RECENT MARKET PATTERNS:
{json.dumps(market_context, indent=2)}

CURRENT STRATEGY PERFORMANCE:
Winning Strategies: {recent_performance.get('winning_strategies', [])}
Losing Strategies: {recent_performance.get('losing_strategies', [])}

Recent Observations:
{json.dumps(recent_performance.get('observations', {}), indent=2)}

YOUR TASK:
Discover a NEW trading strategy that would work well in current conditions.

REQUIREMENTS:
1. Must be SPECIFIC and TESTABLE (not vague like "buy momentum stocks")
2. Must have CLEAR entry and exit rules
3. Must work on NSE India stocks
4. Should exploit a pattern you see in the data
5. Should be DIFFERENT from existing strategies

Provide strategy in this EXACT JSON format:
{{
  "name": "<descriptive name, e.g., 'Post-RBI Bank Momentum'>",
  
  "description": "<2-3 sentence description of the strategy>",
  
  "hypothesis": "<why you think this will work>",
  
  "market_edge": "<what inefficiency is this exploiting>",
  
  "entry_conditions": [
    "<specific condition 1, e.g., 'Stock is bank sector'>",
    "<specific condition 2, e.g., 'RBI rate decision announced in last 24 hours'>",
    "<specific condition 3, e.g., 'Stock up >2% on decision day'>",
    ...
  ],
  
  "exit_conditions": [
    "<exit condition 1, e.g., 'End of day'>",
    "<exit condition 2, e.g., 'Profit target: +3%'>",
    "<exit condition 3, e.g., 'Stop loss: -1.5%'>"
  ],
  
  "position_sizing": "<how to size positions, e.g., 'Equal weight, max 5% per position'>",
  
  "risk_management": [
    "<risk rule 1>",
    "<risk rule 2>"
  ],
  
  "indicators_needed": [
    "<indicator 1, e.g., 'Price'>",
    "<indicator 2, e.g., 'RSI'>",
    ...
  ],
  
  "expected_frequency": "<how often this trades, e.g., '2-3 times per month'>",
  
  "best_market_conditions": "<when this works best, e.g., '{regime} regime'>",
  
  "pseudocode": [
    "# Step-by-step logic",
    "1. Check if RBI announcement today",
    "2. Filter for bank stocks",
    "3. If stock up >2%, enter long",
    "4. Exit end of day or at target/stop",
    ...
  ]
}}

CRITICAL: Return ONLY valid JSON. Be creative but specific!
"""
        
        return prompt
    
    def _parse_strategy(self, text: str) -> Dict:
        """Parse strategy from Claude's response"""
        
        # Clean up
        text = text.strip()
        if text.startswith('```json'):
            text = text[7:]
        if text.startswith('```'):
            text = text[3:]
        if text.endswith('```'):
            text = text[:-3]
        text = text.strip()
        
        # Parse JSON
        strategy = json.loads(text)
        
        # Add metadata
        strategy['discovered_at'] = datetime.now().isoformat()
        strategy['status'] = 'DISCOVERED'
        
        return strategy
    
    def _generate_strategy_code(self, strategy: Dict) -> str:
        """
        Generate Python code for the strategy
        
        This converts the JSON strategy into executable trading code
        """
        
        code = f"""
# Auto-generated strategy: {strategy['name']}
# Discovered: {strategy['discovered_at']}
# Hypothesis: {strategy['hypothesis']}

def {strategy['name'].lower().replace(' ', '_').replace('-', '_')}(data, position_info):
    '''
    {strategy['description']}
    
    Entry Conditions:
"""
        
        for condition in strategy['entry_conditions']:
            code += f"    - {condition}\n"
        
        code += """
    Exit Conditions:
"""
        
        for condition in strategy['exit_conditions']:
            code += f"    - {condition}\n"
        
        code += """    '''
    
    signal = 0  # -1=SELL, 0=HOLD, 1=BUY
    confidence = 0.5
    
"""
        
        # Generate entry logic from conditions
        code += "    # Entry Logic\n"
        for i, condition in enumerate(strategy['entry_conditions']):
            code += f"    # Condition {i+1}: {condition}\n"
            code += "    # TODO: Implement this condition\n"
        
        code += """
    # Exit Logic
    if position_info['is_open']:
        # TODO: Check exit conditions
        pass
    
    return {{
        'signal': signal,
        'confidence': confidence,
        'strategy': '{strategy['name']}',
        'reason': 'Auto-generated strategy'
    }}
"""
        
        return code
    
    def _backtest_strategy(self, strategy: Dict) -> Dict:
        """
        Run only through an explicitly configured real-data backtester.
        """
        runner = getattr(self.backtester, "backtest_strategy", None)
        if not callable(runner):
            logger.warning(
                "No real-data backtest adapter configured for %s; results are unavailable",
                strategy.get("name", "unnamed strategy"),
            )
            return {
                "available": False,
                "status": "NOT_BACKTESTED",
                "reason": "A real-data backtester with backtest_strategy(strategy) is required.",
            }

        results = runner(strategy)
        if not isinstance(results, dict):
            raise TypeError("backtest_strategy(strategy) must return a results dictionary")
        if results.get("available") is False:
            return results
        results.setdefault("available", True)
        return results
    
    def _calculate_max_drawdown(self, pnls: np.array) -> float:
        """Calculate maximum drawdown"""
        cumulative = np.cumsum(pnls)
        running_max = np.maximum.accumulate(cumulative)
        drawdown = (cumulative - running_max)
        max_dd = drawdown.min() if len(drawdown) > 0 else 0
        return max_dd
    
    def _evaluate_strategy(self, results: Dict) -> bool:
        """
        Evaluate if strategy meets criteria
        
        Criteria for acceptance:
        - Sharpe > 1.5
        - Win rate > 55%
        - Profit factor > 1.3
        - Min 20 trades
        """
        
        required = {'sharpe', 'win_rate', 'profit_factor', 'num_trades'}
        if not required.issubset(results):
            return False

        sharpe_ok = results['sharpe'] > 1.5
        win_rate_ok = results['win_rate'] > 0.55
        profit_factor_ok = results['profit_factor'] > 1.3
        min_trades_ok = results['num_trades'] >= 20
        
        return all([sharpe_ok, win_rate_ok, profit_factor_ok, min_trades_ok])
    
    def auto_discovery_loop(
        self,
        market_data: Dict,
        num_strategies: int = 5
    ) -> List[Dict]:
        """
        Run auto-discovery to find multiple strategies
        
        Useful for:
        - Monthly strategy refresh
        - Adapting to new market regimes
        - Continuous improvement
        """
        
        logger.info(f"Starting auto-discovery loop for {num_strategies} strategies...")
        
        discovered = []
        
        for i in range(num_strategies):
            logger.info(f"\nDiscovery iteration {i+1}/{num_strategies}")
            
            # Generate varied market contexts to get different strategies
            context = self._generate_market_context(market_data, variation=i)
            
            strategy = self.discover_strategy(
                market_context=context,
                recent_performance=market_data.get('performance', {}),
                regime=market_data.get('regime', 'TRENDING')
            )
            
            discovered.append(strategy)
        
        # Summary
        successful = [s for s in discovered if s.get('successful')]
        
        logger.info(f"\n{'='*80}")
        logger.info("AUTO-DISCOVERY COMPLETE:")
        logger.info(f"  Strategies Tested: {len(discovered)}")
        logger.info(f"  Successful: {len(successful)}")
        logger.info(f"  Success Rate: {len(successful)/len(discovered):.1%}")
        
        if successful:
            logger.info("\n🎉 SUCCESSFUL STRATEGIES:")
            for s in successful:
                results = s['backtest_results']
                logger.info(
                    f"  • {s['name']}: "
                    f"Sharpe {results['sharpe']:.2f}, "
                    f"WR {results['win_rate']:.1%}"
                )
        
        return discovered
    
    def _generate_market_context(self, base_data: Dict, variation: int) -> Dict:
        """Generate slightly varied context to explore different strategies"""
        
        contexts = [
            {
                'focus': 'momentum',
                'patterns': ['Strong uptrends', 'Volume spikes', 'Breakouts'],
                'opportunities': 'Trend-following strategies'
            },
            {
                'focus': 'mean_reversion',
                'patterns': ['Oversold bounces', 'Range-bound trading', 'Support/resistance'],
                'opportunities': 'Mean reversion plays'
            },
            {
                'focus': 'event_driven',
                'patterns': ['Earnings reactions', 'News events', 'RBI decisions'],
                'opportunities': 'Event-based strategies'
            },
            {
                'focus': 'volatility',
                'patterns': ['VIX spikes', 'ATR expansion', 'Volatility clustering'],
                'opportunities': 'Volatility-based strategies'
            },
            {
                'focus': 'sector_rotation',
                'patterns': ['Sector performance shifts', 'Relative strength', 'Leadership changes'],
                'opportunities': 'Sector rotation strategies'
            }
        ]
        
        return contexts[variation % len(contexts)]


# Example usage
if __name__ == "__main__":
    generator = StrategyGenerator(event_bus=None, config={"LLM_PROVIDER": "auto"})
    market_context = {
        'recent_trends': 'Bank stocks rallying after RBI rate cuts',
        'volatility': 'Moderate (VIX: 15)',
        'sector_leaders': ['Banking', 'Financial Services'],
        'sector_laggards': ['Auto', 'Real Estate']
    }
    
    recent_performance = {
        'winning_strategies': ['EMA Cross', 'Breakout'],
        'losing_strategies': ['RSI Reversion', 'MACD'],
        'observations': {
            'trend_strength': 'Strong uptrends',
            'mean_reversion': 'Not working well',
            'event_reactions': 'Strong momentum after RBI'
        }
    }
    strategy = generator.discover_strategy(
        market_context=market_context,
        recent_performance=recent_performance,
        regime='TRENDING'
    )
    if strategy.get("error"):
        raise SystemExit(strategy["error"])
    results = strategy.get("backtest_results", {})
    print(f"Candidate: {strategy['name']}")
    if not results.get("available"):
        print(f"Status: NOT_BACKTESTED ({results.get('reason', 'No real-data adapter configured')})")
    else:
        print(
            "Screening metrics: "
            f"trades={results.get('num_trades', 0)}, "
            f"win_rate={results.get('win_rate', 0):.1%}, "
            f"Sharpe={results.get('sharpe', 0):.2f}, "
            f"profit_factor={results.get('profit_factor', 0):.2f}"
        )
    print("Generated proposals require independent validation and manual registration.")
