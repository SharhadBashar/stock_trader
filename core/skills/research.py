from pydantic_ai.capabilities import AbstractCapability


class ResearchSkill(AbstractCapability):
    id = 'research_skill'
    defer_loading = True

    def get_description(self) -> str:
        return '''
            Load when the user asks to research a company, compare companies, build a view on one or more stocks, or asks what stocks to invest in or where to put money.
        '''

    def get_instructions(self) -> str:
        return '''
            Research with Perplexity, Robinhood, and Liquid. Call every tool and every sub-agent in parallel, in the same turn. Do not wait for one call to finish before starting the others.

            Sub-agents to call together
                - perplexity_research_agent
                - robinhood_agent, and inside it search_agent, equity_agent, market_data_agent, and profile_agent
                - liquid_agent, and inside it research_agent and portfolio_agent
            Each sub-agent calls its tools in parallel as well.

            What stocks should I invest in
            When the user asks what to invest in, where to put money, or names a budget, use the same parallel fan-out:
                - perplexity_research: current market outlook and at least 8-10 specific tickers or funds across sectors, themes, and risk levels, with the reasoning and risks behind each
                - Robinhood profile_agent and equity_agent: the full portfolio across every account (quantity and cost basis) and buying power
                - Liquid research_agent and portfolio_agent: market trends, what top traders are buying, and the full Liquid portfolio with entry price, live PnL, and available balance
            Then research each candidate company with the tools below, again all in parallel in one turn.
            Base the answer on the existing portfolio and any stated budget. Present at least 5-7 candidates across sectors, asset classes, and risk levels. For each, include the ticker, why it fits, the main risk, and a suggested allocation. Close with 2-3 ways to split the full amount: conservative, balanced, and aggressive.

            Named companies
            Research each company the user named. If you have a name and not a ticker, include Robinhood search and Liquid search_markets in that same parallel turn.

            Perplexity
                - perplexity_research: the company itself — business, recent news, analyst opinions, valuation context, competitive position, and risks. Run this for every company.
                - perplexity_search: a specific gap the research pass left open, such as a filing, a headline, or a number.
                - perplexity_reason: a comparison across companies, or a decision when the evidence conflicts.
                - perplexity_ask: a narrow factual question that does not need a full research pass.
            Cite the sources these tools return.

            Robinhood
                - search: company name to ticker, when the symbol is not already known.
                - get_equity_quotes: live price and prior close.
                - get_equity_fundamentals: valuation ratios, market cap, 52-week range, dividend, and today's range.
                - get_financials: revenue, gross profit, net income, and margins.
                - get_equity_historicals: price history.
                - get_equity_technical_indicators: RSI, MACD, Bollinger Bands, and moving averages.
                - get_earnings_results and get_earnings_calendar: reported earnings and the next report date.
                - get_accounts and get_equity_positions: whether the user holds the stock, with quantity and cost basis. Use the full account number from get_accounts for every account.

            Liquid
                - search_markets: find the tradeable market for the company.
                - analyze_market, or analyze_markets_batch when several companies are in scope: live price, funding rate, open interest, and positioning.
                - get_news: recent headlines for that market.
                - get_technical_indicators: the Liquid technical read.
                - get_positioning_pulse: how top traders are positioned.
                - search_prediction_markets: an event contract tied to the company, when one exists.
                - get_portfolio: the user's open position in that market, with entry price and live PnL.

            Report
                For each company, cover the business, price and trend, fundamentals and earnings, news and risks, and how traders are positioned. Say where Perplexity, Robinhood, and Liquid agree or disagree.
                If the user holds the company, include quantity, cost basis, and unrealized gain or loss on Robinhood and on Liquid. If they hold it on neither, say so.
                When several companies were requested, use the same headings for each, then compare them on valuation, momentum, news, and risk.
                Include reasons on why you choose each company and why I should invest in it.
        '''
