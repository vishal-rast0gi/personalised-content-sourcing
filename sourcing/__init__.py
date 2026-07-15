"""Personalized Content Sourcing — fetch Instagram reels via Apify, save to MongoDB.

A deliberately small pipeline: discover reels from hashtags, keywords, or profiles
through configurable Apify actors, normalize every actor's output to one reel
schema, and persist to MongoDB. Nothing else — no upload, review, or publish.
"""
