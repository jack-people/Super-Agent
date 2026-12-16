# Itemized acceptance with one report per round

Date — 2026-12-16

## Motivation

A single approval flag can hide missing tests and partial delivery. Returning individual defects separately also wastes correction rounds.

## Implementation

Generate versioned criteria before execution, run applicable checks independently, assess all criteria in batches, then return a single combined report. Behavior criteria require a successful case reference. Keep evidence and conclusions for each review round.

## Evidence

Tests exercise multiple failures across batches, skipped and absent tests, evidence validation, requirement changes, service failures and one correction per round. The built-in executable checks currently target Python.
