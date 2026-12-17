"""fyp2mp3 - YouTube music downloader + recommender for LLM agents.

Core anti-bot strategy (learned from a known-working setup):
  * browser cookies from a signed-in chromium profile
  * a local SOCKS5 proxy for IP reputation
  * YouTube player-client rotation to dodge 'not a bot' walls
  * polite throttling between requests
"""

__version__ = "0.1.0"