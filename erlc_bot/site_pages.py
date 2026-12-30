from __future__ import annotations

import html
import os
from datetime import datetime, timezone

DEFAULT_PORTFOLIO_URL = "https://joeysamf.dev"
DEFAULT_INVITE_URL = "https://invite.joeysamf.dev"

_LANDING_CSS = """
html {
  scroll-behavior: smooth;
}

/* Top scroll progress hairline */
.scroll-progress {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  height: 2px;
  z-index: 60;
  background: rgba(255, 255, 255, 0.04);
  pointer-events: none;
}

.scroll-progress-bar {
  height: 100%;
  width: 100%;
  transform-origin: left center;
  transform: scaleX(0);
  background: linear-gradient(90deg, rgba(255, 255, 255, 0.5), #ffffff 60%, rgba(52, 211, 153, 0.95));
  box-shadow: 0 0 12px rgba(255, 255, 255, 0.5);
  will-change: transform;
}

/* Depth-parallax starfield */
.landing-stars {
  position: fixed;
  inset: 0;
  width: 100%;
  height: 100%;
  z-index: 0;
  pointer-events: none;
  display: block;
}

/* Morphing ambient scene glow orbs */
.scene-backdrop {
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  overflow: hidden;
}

.scene-orb {
  position: absolute;
  width: min(760px, 90vw);
  height: min(760px, 90vw);
  border-radius: 50%;
  filter: blur(110px);
  opacity: 0.24;
  transform: translate3d(-50%, -50%, 0);
  transition:
    left 1.15s cubic-bezier(0.22, 1, 0.36, 1),
    top 1.15s cubic-bezier(0.22, 1, 0.36, 1),
    background 1.15s ease,
    opacity 1.15s ease,
    transform 1.15s cubic-bezier(0.22, 1, 0.36, 1);
  will-change: left, top, transform;
}

.scene-orb-a {
  left: 50%;
  top: 24%;
  background: radial-gradient(circle, rgba(255, 255, 255, 0.36) 0%, rgba(52, 211, 153, 0.16) 45%, transparent 72%);
}

.scene-orb-b {
  width: min(560px, 75vw);
  height: min(560px, 75vw);
  left: 78%;
  top: 78%;
  opacity: 0.16;
  background: radial-gradient(circle, rgba(148, 163, 184, 0.28) 0%, transparent 70%);
}

body[data-active-scene="2"] .scene-orb-a {
  left: 72%;
  top: 44%;
  opacity: 0.26;
  background: radial-gradient(circle, rgba(52, 211, 153, 0.42) 0%, rgba(56, 189, 248, 0.16) 48%, transparent 72%);
}
body[data-active-scene="2"] .scene-orb-b {
  left: 20%;
  top: 66%;
  background: radial-gradient(circle, rgba(35, 165, 90, 0.26) 0%, transparent 70%);
}

body[data-active-scene="3"] .scene-orb-a {
  left: 28%;
  top: 46%;
  opacity: 0.27;
  background: radial-gradient(circle, rgba(129, 140, 248, 0.44) 0%, rgba(192, 132, 252, 0.18) 48%, transparent 72%);
}
body[data-active-scene="3"] .scene-orb-b {
  left: 80%;
  top: 32%;
  background: radial-gradient(circle, rgba(99, 102, 241, 0.24) 0%, transparent 70%);
}

body[data-active-scene="4"] .scene-orb-a {
  left: 72%;
  top: 50%;
  opacity: 0.25;
  background: radial-gradient(circle, rgba(251, 191, 36, 0.34) 0%, rgba(244, 63, 94, 0.18) 48%, transparent 72%);
}
body[data-active-scene="4"] .scene-orb-b {
  left: 24%;
  top: 30%;
  background: radial-gradient(circle, rgba(245, 158, 11, 0.2) 0%, transparent 70%);
}

body[data-active-scene="5"] .scene-orb-a {
  left: 30%;
  top: 50%;
  opacity: 0.26;
  background: radial-gradient(circle, rgba(56, 189, 248, 0.38) 0%, rgba(226, 232, 240, 0.18) 48%, transparent 72%);
}
body[data-active-scene="5"] .scene-orb-b {
  left: 78%;
  top: 70%;
  background: radial-gradient(circle, rgba(125, 211, 252, 0.24) 0%, transparent 70%);
}

body[data-active-scene="6"] .scene-orb-a {
  left: 50%;
  top: 54%;
  opacity: 0.28;
  background: radial-gradient(circle, rgba(255, 255, 255, 0.4) 0%, rgba(52, 211, 153, 0.18) 45%, transparent 72%);
}
body[data-active-scene="6"] .scene-orb-b {
  left: 50%;
  top: 22%;
  background: radial-gradient(circle, rgba(255, 255, 255, 0.22) 0%, transparent 70%);
}

/* Right-side floating Scene Rail */
.scene-rail {
  position: fixed;
  right: 22px;
  top: 50%;
  transform: translateY(-50%);
  z-index: 45;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 14px;
  padding: 12px 10px;
  border-radius: 999px;
  background: rgba(10, 10, 14, 0.56);
  border: 1px solid rgba(255, 255, 255, 0.08);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
}

.scene-rail-track {
  position: absolute;
  right: 16px;
  top: 18px;
  bottom: 18px;
  width: 1px;
  background: rgba(255, 255, 255, 0.1);
  pointer-events: none;
}

.scene-rail-fill {
  width: 100%;
  height: 100%;
  transform-origin: top center;
  transform: scaleY(0);
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.9), rgba(52, 211, 153, 0.9));
  will-change: transform;
}

.rail-dot {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: none;
  border: none;
  padding: 2px 3px;
  cursor: pointer;
  color: var(--text-muted);
  font-family: var(--font-mono);
  font-size: 10px;
  letter-spacing: 0.06em;
  transition: color 0.2s ease;
}

.rail-dot-label {
  position: absolute;
  right: 24px;
  white-space: nowrap;
  padding: 3px 8px;
  border-radius: 999px;
  background: rgba(12, 12, 16, 0.92);
  border: 1px solid var(--border);
  color: var(--text);
  opacity: 0;
  transform: translateX(6px);
  pointer-events: none;
  transition: opacity 0.18s ease, transform 0.18s ease;
}

.rail-dot:hover .rail-dot-label,
.rail-dot:focus-visible .rail-dot-label {
  opacity: 1;
  transform: translateX(0);
}

.rail-dot-pip {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.26);
  border: 1px solid rgba(255, 255, 255, 0.24);
  transition: transform 0.25s cubic-bezier(0.22, 1, 0.36, 1), background 0.25s ease, box-shadow 0.25s ease;
}

.rail-dot.is-active .rail-dot-pip {
  background: #ffffff;
  border-color: #ffffff;
  transform: scale(1.45);
  box-shadow: 0 0 12px rgba(255, 255, 255, 0.75);
}

/* Main scenes container */
.scenes-wrap {
  position: relative;
  z-index: 1;
  width: 100%;
  flex: 1;
  overflow-x: clip;
}

.scene {
  position: relative;
  min-height: 100svh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 96px 24px 88px;
  scroll-margin-top: 12px;
}

.scene + .scene::before {
  content: "";
  position: absolute;
  top: 0;
  left: 50%;
  transform: translateX(-50%);
  width: min(1040px, calc(100% - 48px));
  height: 1px;
  background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.09) 25%, rgba(255, 255, 255, 0.09) 75%, transparent);
}

.scene-inner {
  width: 100%;
  max-width: 1120px;
  margin: 0 auto;
}

/* Choreographed reveal transitions */
.reveal {
  opacity: 0;
  transform: translate3d(0, 32px, 0) scale(0.975);
  filter: blur(8px);
  transition:
    opacity 0.85s cubic-bezier(0.16, 1, 0.3, 1) calc(var(--d, 0) * 95ms),
    transform 0.9s cubic-bezier(0.16, 1, 0.3, 1) calc(var(--d, 0) * 95ms),
    filter 0.85s cubic-bezier(0.16, 1, 0.3, 1) calc(var(--d, 0) * 95ms);
  will-change: opacity, transform, filter;
}

.reveal-left {
  transform: translate3d(-38px, 14px, 0) scale(0.975);
}

.reveal-right {
  transform: translate3d(38px, 14px, 0) scale(0.975);
}

.reveal-zoom {
  transform: translate3d(0, 26px, 0) scale(0.92);
}

.scene[data-scene-active="true"] .reveal {
  opacity: 1;
  transform: translate3d(0, 0, 0) scale(1);
  filter: blur(0);
}

/* Continuous scroll-linked parallax wrappers */
.parallax-slow {
  transform: translate3d(0, calc(var(--scene-p, 0) * -22px), 0);
  will-change: transform;
}

.parallax-mid {
  transform: translate3d(0, calc(var(--scene-p, 0) * -40px), 0);
  will-change: transform;
}

.parallax-float {
  transform: translate3d(calc(var(--scene-p, 0) * 14px), calc(var(--scene-p, 0) * -54px), 0);
  will-change: transform;
}

/* Scene 01: Hero Arrival */
.scene-hero {
  padding-top: 64px;
  padding-bottom: 84px;
}

.hero-stage {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  max-width: 820px;
  margin: 0 auto;
  transform: translate3d(0, calc(max(0, var(--scene-p, 0)) * -34px), 0) scale(calc(1 - max(0, var(--scene-p, 0)) * 0.045));
  opacity: calc(1 - max(0, var(--scene-p, 0)) * 0.45);
  will-change: transform, opacity;
}

.hero-kicker {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 24px;
}

.hero-avatar-wrap {
  position: relative;
  width: clamp(144px, 20vw, 184px);
  height: clamp(144px, 20vw, 184px);
  margin-bottom: 28px;
}

.hero-avatar-ring {
  position: absolute;
  inset: -14px;
  border-radius: 50%;
  border: 1px solid rgba(255, 255, 255, 0.16);
  animation: pulseRing 3.4s cubic-bezier(0.22, 1, 0.36, 1) infinite;
}

.hero-avatar-ring:nth-child(2) {
  inset: -30px;
  border-color: rgba(52, 211, 153, 0.2);
  animation-delay: 1.1s;
}

@keyframes pulseRing {
  0% { transform: scale(0.92); opacity: 0.7; }
  70% { transform: scale(1.16); opacity: 0; }
  100% { transform: scale(1.16); opacity: 0; }
}

.hero-avatar {
  position: relative;
  width: 100%;
  height: 100%;
  border-radius: 50%;
  object-fit: cover;
  border: 2px solid var(--border-strong);
  background: #111116;
  display: block;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.7), 0 0 40px rgba(255, 255, 255, 0.06);
}

.hero-avatar-dot {
  position: absolute;
  right: 8px;
  bottom: 8px;
  width: 28px;
  height: 28px;
  border-radius: 50%;
  background: var(--online);
  border: 4px solid var(--bg);
  box-shadow: 0 0 14px rgba(35, 165, 90, 0.75);
}

.landing-title {
  margin: 0;
  font-size: clamp(38px, 6.2vw, 68px);
  font-weight: 700;
  letter-spacing: -0.045em;
  line-height: 1.02;
  background: linear-gradient(180deg, #ffffff 0%, #dcdce4 58%, #9a9aa8 100%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}

.landing-sub {
  margin: 20px 0 0;
  max-width: 610px;
  font-size: clamp(15px, 1.8vw, 17px);
  line-height: 1.65;
  color: var(--text-secondary);
}

.hero-actions {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 30px;
}

.hero-metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  width: 100%;
  max-width: 600px;
  margin-top: 38px;
}

.metric-chip {
  position: relative;
  padding: 14px 16px;
  border-radius: 16px;
  background: var(--surface);
  border: 1px solid var(--border);
  backdrop-filter: blur(20px);
  -webkit-backdrop-filter: blur(20px);
  text-align: center;
  overflow: hidden;
  transition: transform 0.25s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.2s ease;
}

.metric-chip:hover {
  transform: translateY(-3px);
  border-color: var(--border-strong);
}

.metric-val {
  font-size: 20px;
  font-weight: 650;
  letter-spacing: -0.025em;
  color: var(--text);
}

.metric-lbl {
  margin-top: 4px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-muted);
}

.scroll-cue {
  position: absolute;
  bottom: 24px;
  left: 50%;
  transform: translateX(-50%);
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  gap: 7px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--text-muted);
  transition: opacity 0.35s ease, transform 0.35s ease;
}

.scroll-cue.is-hidden {
  opacity: 0;
  transform: translate(-50%, 10px);
  pointer-events: none;
}

.scroll-cue-mouse {
  width: 18px;
  height: 28px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.24);
  display: flex;
  justify-content: center;
  padding-top: 5px;
}

.scroll-cue-wheel {
  width: 2px;
  height: 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.8);
  animation: scrollWheel 1.7s ease-in-out infinite;
}

@keyframes scrollWheel {
  0% { transform: translateY(0); opacity: 1; }
  70% { transform: translateY(8px); opacity: 0; }
  100% { transform: translateY(0); opacity: 0; }
}

/* Split Scene Layout */
.scene-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.12fr);
  gap: clamp(28px, 5vw, 68px);
  align-items: center;
}

.scene-grid-flip {
  grid-template-columns: minmax(0, 1.12fr) minmax(0, 1fr);
}

.scene-copy {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.scene-tag-row {
  display: inline-flex;
  align-items: center;
  gap: 10px;
}

.scene-num {
  font-family: var(--font-mono);
  font-size: 11px;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--text-muted);
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.03);
}

.scene-eyebrow {
  font-family: var(--font-mono);
  font-size: 11px;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--text-secondary);
}

.scene-title {
  margin: 0;
  font-size: clamp(28px, 3.8vw, 44px);
  font-weight: 700;
  letter-spacing: -0.035em;
  line-height: 1.08;
  background: linear-gradient(180deg, #ffffff 0%, #c8c8d4 100%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}

.scene-desc {
  margin: 0;
  font-size: 15px;
  line-height: 1.66;
  color: var(--text-secondary);
}

.feature-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 4px;
}

.feature-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 12px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.035);
  border: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--text);
  transition: border-color 0.2s ease, background 0.2s ease, transform 0.2s ease;
}

.feature-chip:hover {
  border-color: var(--border-hover);
  background: rgba(255, 255, 255, 0.075);
  transform: translateY(-1px);
}

.feature-chip-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.65);
}

.feature-chip-dot.green { background: #34d399; box-shadow: 0 0 8px rgba(52, 211, 153, 0.7); }
.feature-chip-dot.indigo { background: #818cf8; box-shadow: 0 0 8px rgba(129, 140, 248, 0.7); }
.feature-chip-dot.amber { background: #fbbf24; box-shadow: 0 0 8px rgba(251, 191, 36, 0.7); }
.feature-chip-dot.sky { background: #38bdf8; box-shadow: 0 0 8px rgba(56, 189, 248, 0.7); }

/* Showcase Glass Stage Cards */
.stage-card {
  position: relative;
  border-radius: 22px;
  padding: 20px;
  background: rgba(12, 12, 16, 0.82);
  border: 1px solid rgba(255, 255, 255, 0.11);
  backdrop-filter: blur(24px) saturate(140%);
  -webkit-backdrop-filter: blur(24px) saturate(140%);
  box-shadow:
    0 30px 90px rgba(0, 0, 0, 0.72),
    inset 0 1px 0 rgba(255, 255, 255, 0.08);
  display: flex;
  flex-direction: column;
  gap: 14px;
  overflow: hidden;
  transition: transform 0.25s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.25s ease;
}

.stage-card::before {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  border-radius: inherit;
  background: radial-gradient(
    380px circle at var(--mx, 50%) var(--my, 0%),
    rgba(255, 255, 255, 0.065),
    transparent 65%
  );
  opacity: 0;
  transition: opacity 0.25s ease;
}

.stage-card:hover::before { opacity: 1; }
.stage-card:hover { border-color: rgba(255, 255, 255, 0.2); }

.stage-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-muted);
}

.live-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(35, 165, 90, 0.14);
  border: 1px solid rgba(35, 165, 90, 0.36);
  color: #86efac;
  font-family: var(--font-mono);
  font-size: 10.5px;
}

.live-badge-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #34d399;
  animation: liveBlink 1.5s ease-in-out infinite;
}

@keyframes liveBlink {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.4; transform: scale(0.8); }
}

/* Telemetry Stats + Animated Capacity Bar */
.mock-stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

.mock-stat {
  padding: 12px;
  border-radius: 13px;
  background: rgba(255, 255, 255, 0.032);
  border: 1px solid rgba(255, 255, 255, 0.07);
}

.mock-stat-k {
  font-family: var(--font-mono);
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--text-muted);
}

.mock-stat-v {
  margin-top: 5px;
  font-size: 16px;
  font-weight: 650;
  color: var(--text);
}

.capacity-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.capacity-track {
  height: 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.07);
  overflow: hidden;
}

.capacity-fill {
  height: 100%;
  width: 70%;
  border-radius: 999px;
  background: linear-gradient(90deg, #23a55a, #34d399, #38bdf8);
  transform-origin: left center;
  transform: scaleX(0);
  transition: transform 1.2s cubic-bezier(0.16, 1, 0.3, 1) 0.35s;
}

.scene[data-scene-active="true"] .capacity-fill {
  transform: scaleX(1);
}

.feed-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.feed-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 12px;
  background: rgba(5, 5, 8, 0.72);
  border: 1px solid rgba(255, 255, 255, 0.065);
  font-size: 12.5px;
}

.feed-row-main {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}

.feed-tag {
  font-family: var(--font-mono);
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.1);
  color: var(--text);
  flex-shrink: 0;
}

.feed-tag.ok { background: rgba(35, 165, 90, 0.14); border-color: rgba(35, 165, 90, 0.32); color: #86efac; }
.feed-tag.warn { background: rgba(240, 178, 50, 0.14); border-color: rgba(240, 178, 50, 0.32); color: #fde68a; }
.feed-tag.info { background: rgba(56, 189, 248, 0.14); border-color: rgba(56, 189, 248, 0.32); color: #bae6fd; }

.feed-text {
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.feed-time {
  font-family: var(--font-mono);
  font-size: 10.5px;
  color: var(--text-muted);
  flex-shrink: 0;
}

/* Scene 03: Layered Tickets & Transcript Stack */
.layered-stage {
  position: relative;
  padding-bottom: 54px;
}

.transcript-float {
  position: relative;
  margin-top: -28px;
  margin-left: 26px;
  z-index: 2;
  background: rgba(16, 16, 22, 0.92);
  border-color: rgba(129, 140, 248, 0.28);
  box-shadow: 0 28px 80px rgba(0, 0, 0, 0.8), 0 0 40px rgba(129, 140, 248, 0.08);
}

.chat-msg {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  padding: 9px 11px;
  border-radius: 11px;
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid rgba(255, 255, 255, 0.055);
}

.chat-av {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  background: linear-gradient(135deg, #272732, #14141b);
  border: 1px solid rgba(255, 255, 255, 0.16);
  display: flex;
  align-items: center;
  justify-content: center;
  font-family: var(--font-mono);
  font-size: 10px;
  color: var(--text);
  flex-shrink: 0;
}

.chat-av.staff {
  background: linear-gradient(135deg, rgba(129, 140, 248, 0.35), rgba(79, 70, 229, 0.25));
  border-color: rgba(129, 140, 248, 0.45);
}

.chat-body {
  min-width: 0;
  flex: 1;
}

.chat-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text);
}

.chat-badge {
  font-family: var(--font-mono);
  font-size: 9.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(129, 140, 248, 0.18);
  color: #c7d2fe;
}

.chat-text {
  margin-top: 3px;
  font-size: 12px;
  line-height: 1.45;
  color: var(--text-secondary);
}

/* Scene 04: Security Console Sheen */
.console-card {
  position: relative;
}

.console-sheen {
  position: absolute;
  inset: -40% -20%;
  background: linear-gradient(115deg, transparent 42%, rgba(251, 191, 36, 0.06) 50%, transparent 58%);
  transform: translateX(-60%);
  pointer-events: none;
  animation: sheenSweep 6s ease-in-out infinite;
}

@keyframes sheenSweep {
  0%, 100% { transform: translateX(-60%); }
  50% { transform: translateX(60%); }
}

.audit-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 11px 13px;
  border-radius: 12px;
  background: rgba(5, 5, 8, 0.72);
  border: 1px solid rgba(255, 255, 255, 0.065);
}

.audit-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
}

.audit-sub {
  margin-top: 2px;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-muted);
}

/* Scene 05: Interactive Browser Setup Wizard Mockup */
.browser-chrome {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border);
}

.browser-dots {
  display: inline-flex;
  gap: 6px;
}

.browser-dots span {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.16);
}

.browser-url {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-secondary);
  padding: 4px 10px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.07);
}

.wiz-tabs {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
}

.wiz-tab {
  padding: 7px 8px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.025);
  color: var(--text-muted);
  font-family: var(--font-mono);
  font-size: 10.5px;
  cursor: pointer;
  transition: background 0.2s ease, border-color 0.2s ease, color 0.2s ease, transform 0.15s ease;
}

.wiz-tab:hover {
  color: var(--text);
  border-color: var(--border-strong);
}

.wiz-tab.is-active {
  background: #f4f4f6;
  color: #09090b;
  border-color: transparent;
  font-weight: 600;
}

.wiz-viewport {
  position: relative;
  min-height: 156px;
}

.wiz-panel {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 10px;
  padding: 14px;
  border-radius: 13px;
  background: rgba(5, 5, 8, 0.78);
  border: 1px solid rgba(255, 255, 255, 0.07);
  opacity: 0;
  transform: translateY(10px) scale(0.98);
  pointer-events: none;
  transition: opacity 0.35s cubic-bezier(0.16, 1, 0.3, 1), transform 0.35s cubic-bezier(0.16, 1, 0.3, 1);
}

.wiz-panel.is-active {
  opacity: 1;
  transform: translateY(0) scale(1);
  pointer-events: auto;
}

.discord-embed-mock {
  border-left: 3px solid #38bdf8;
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.03);
}

.discord-embed-title {
  font-size: 13px;
  font-weight: 650;
  color: var(--text);
}

.discord-embed-desc {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.45;
}

/* Scene 06: 3-Step Timeline + Grand Finale */
.scene-finale {
  flex-direction: column;
  padding-bottom: 56px;
}

.finale-head {
  text-align: center;
  max-width: 680px;
  margin: 0 auto 38px;
}

.timeline-wrap {
  position: relative;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
  margin-bottom: 34px;
}

.timeline-beam {
  position: absolute;
  top: 26px;
  left: 16%;
  right: 16%;
  height: 2px;
  background: rgba(255, 255, 255, 0.07);
  overflow: hidden;
  pointer-events: none;
}

.timeline-beam-fill {
  height: 100%;
  width: 100%;
  background: linear-gradient(90deg, rgba(255, 255, 255, 0.35), #ffffff, #34d399);
  transform-origin: left center;
  transform: scaleX(0);
  transition: transform 1.2s cubic-bezier(0.16, 1, 0.3, 1) 0.3s;
}

.scene[data-scene-active="true"] .timeline-beam-fill {
  transform: scaleX(1);
}

.step-card {
  position: relative;
  z-index: 1;
  gap: 10px;
}

.step-num {
  display: inline-flex;
  align-items: center;
  width: fit-content;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text);
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.14);
  letter-spacing: 0.06em;
}

.step-title {
  margin: 2px 0 0;
  font-size: 17px;
  font-weight: 650;
  letter-spacing: -0.02em;
}

.step-desc {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.58;
  color: var(--text-secondary);
}

.finale-cta {
  text-align: center;
  padding: 36px 28px;
  border-radius: 24px;
  background: linear-gradient(180deg, rgba(20, 20, 26, 0.86) 0%, rgba(10, 10, 14, 0.86) 100%);
  border: 1px solid rgba(255, 255, 255, 0.14);
  backdrop-filter: blur(24px);
  -webkit-backdrop-filter: blur(24px);
  box-shadow: 0 30px 90px rgba(0, 0, 0, 0.72), inset 0 1px 0 rgba(255, 255, 255, 0.1);
}

.finale-cta h3 {
  margin: 0;
  font-size: clamp(22px, 3vw, 30px);
  font-weight: 700;
  letter-spacing: -0.03em;
}

.finale-cta p {
  margin: 10px auto 0;
  max-width: 500px;
  font-size: 14.5px;
  color: var(--text-secondary);
  line-height: 1.6;
}

.finale-cta .hero-actions {
  margin-top: 24px;
}

@media (max-width: 960px) {
  .scene-rail {
    display: none;
  }
  .scene {
    min-height: auto;
    padding: 68px 18px;
  }
  .scene-hero {
    min-height: 92svh;
    padding-top: 44px;
    padding-bottom: 64px;
  }
  .scene-grid,
  .scene-grid-flip {
    grid-template-columns: 1fr;
    gap: 24px;
  }
  .scene-grid-flip .scene-copy {
    order: -1;
  }
  .timeline-wrap {
    grid-template-columns: 1fr;
  }
  .timeline-beam {
    display: none;
  }
  .transcript-float {
    margin-left: 0;
    margin-top: 12px;
  }
  .layered-stage {
    padding-bottom: 0;
  }
}

@media (max-width: 640px) {
  /* Smooth vertical-only reveals on mobile (prevents any horizontal jitter) */
  .reveal-left,
  .reveal-right {
    transform: translate3d(0, 22px, 0) scale(0.98);
  }
  .parallax-slow,
  .parallax-mid,
  .parallax-float {
    transform: none !important;
  }

  .scene {
    padding: 54px 14px;
  }
  .scene-hero {
    min-height: calc(100svh - 68px);
    padding: 28px 14px 44px;
  }
  .hero-kicker {
    margin-bottom: 18px;
  }
  .hero-avatar-wrap {
    width: 132px;
    height: 132px;
    margin-bottom: 22px;
  }
  .hero-avatar-dot {
    width: 24px;
    height: 24px;
    right: 6px;
    bottom: 6px;
  }
  .landing-title {
    font-size: clamp(32px, 9.5vw, 44px);
  }
  .landing-sub {
    margin-top: 14px;
    font-size: 14.5px;
    line-height: 1.58;
  }
  .hero-actions {
    width: 100%;
    max-width: 340px;
    margin-top: 24px;
    gap: 8px;
  }
  .hero-actions .btn-lg {
    width: 100%;
    height: 44px;
    font-size: 14px;
  }
  .hero-metrics {
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
    margin-top: 26px;
  }
  .metric-chip {
    padding: 11px 6px;
    border-radius: 13px;
  }
  .metric-val {
    font-size: 16px;
  }
  .metric-lbl {
    font-size: 9px;
    letter-spacing: 0.04em;
  }
  .scroll-cue {
    display: none;
  }

  .scene-title {
    font-size: clamp(24px, 7.5vw, 32px);
  }
  .scene-desc {
    font-size: 14px;
    line-height: 1.6;
  }
  .feature-chips {
    gap: 6px;
  }
  .feature-chip {
    padding: 6px 10px;
    font-size: 12px;
  }

  .stage-card {
    padding: 15px;
    border-radius: 18px;
    gap: 12px;
  }
  .stage-bar {
    font-size: 10px;
    flex-wrap: wrap;
  }
  .mock-stats {
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 7px;
  }
  .mock-stat {
    padding: 9px 8px;
    border-radius: 10px;
  }
  .mock-stat-k {
    font-size: 9px;
  }
  .mock-stat-v {
    font-size: 13.5px;
    margin-top: 4px;
  }
  .feed-row {
    padding: 9px 10px;
    gap: 8px;
    flex-wrap: wrap;
  }
  .feed-row-main {
    flex: 1 1 auto;
  }
  .feed-text {
    white-space: normal;
    line-height: 1.35;
    font-size: 12px;
  }
  .audit-row {
    padding: 10px 11px;
    flex-wrap: wrap;
    gap: 8px;
  }
  .audit-title {
    font-size: 12.5px;
  }
  .audit-sub {
    font-size: 10.5px;
  }

  .browser-chrome {
    gap: 6px;
  }
  .browser-url {
    font-size: 10px;
    padding: 3px 8px;
  }
  .wiz-tabs {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 6px;
  }
  .wiz-tab {
    padding: 8px 6px;
    font-size: 11px;
  }
  .wiz-viewport {
    min-height: 190px;
  }
  .wiz-panel {
    padding: 12px;
  }

  .finale-head {
    margin-bottom: 24px;
  }
  .timeline-wrap {
    gap: 12px;
    margin-bottom: 24px;
  }
  .finale-cta {
    padding: 26px 18px;
    border-radius: 20px;
  }
  .finale-cta .hero-actions {
    margin-left: auto;
    margin-right: auto;
  }
  .site-footer {
    flex-direction: column;
    text-align: center;
    gap: 10px;
    padding: 18px 14px 28px;
  }
}

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  .reveal,
  .reveal-left,
  .reveal-right,
  .reveal-zoom {
    opacity: 1 !important;
    transform: none !important;
    filter: none !important;
    transition: none !important;
  }
  .parallax-slow,
  .parallax-mid,
  .parallax-float,
  .hero-stage {
    transform: none !important;
    opacity: 1 !important;
  }
  .capacity-fill,
  .timeline-beam-fill {
    transform: scaleX(1) !important;
    transition: none !important;
  }
  .hero-avatar-ring,
  .scroll-cue-wheel,
  .live-badge-dot,
  .console-sheen {
    animation: none !important;
  }
}
"""

_ICON_DISCORD = (
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
    '<path d="M20.317 4.37a19.791 19.791 0 0 0-4.885-1.515.074.074 0 0 0-.079.037c-.21.375-.444.864-.608 1.25a18.27 18.27 0 0 0-5.487 0 12.64 12.64 0 0 0-.617-1.25.077.077 0 0 0-.079-.037A19.736 19.736 0 0 0 3.677 4.37a.07.07 0 0 0-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 0 0 .031.057 19.9 19.9 0 0 0 5.993 3.03.078.078 0 0 0 .084-.028c.462-.63.874-1.295 1.226-1.994.021-.041.001-.09-.041-.106a13.107 13.107 0 0 1-1.872-.892.077.077 0 0 1-.008-.128 10.2 10.2 0 0 0 .372-.292.074.074 0 0 1 .077-.01c3.928 1.793 8.18 1.793 12.062 0a.074.074 0 0 1 .078.01c.12.098.246.198.373.292a.077.077 0 0 1-.006.127 12.299 12.299 0 0 1-1.873.892.077.077 0 0 0-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 0 0 .084.028 19.839 19.839 0 0 0 6.002-3.03.077.077 0 0 0 .032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 0 0-.031-.028zM8.02 15.33c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.956-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.956 2.418-2.157 2.418zm7.975 0c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.955-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.946 2.418-2.157 2.418z"/>'
    "</svg>"
)

_ICON_ARROW_UP_RIGHT = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M7 17 17 7"/>'
    '<path d="M8 7h9v9"/>'
    "</svg>"
)

_ICON_PLUS = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<line x1="12" y1="5" x2="12" y2="19"/>'
    '<line x1="5" y1="12" x2="19" y2="12"/>'
    "</svg>"
)


def _format_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:,}"


def render_bot_home_page(
    *,
    guild_count: int = 0,
    member_count: int = 0,
    latency_ms: int | None = None,
    logged_in_user: str | None = None,
    logged_in_avatar: str | None = None,
    is_owner: bool = False,
) -> str:
    """Render the vector.joeysamf.dev scene-by-scene scroll landing page."""
    portfolio_url = (
        os.getenv("PORTFOLIO_BASE_URL", DEFAULT_PORTFOLIO_URL).strip().rstrip("/")
        or DEFAULT_PORTFOLIO_URL
    )
    invite_url = (
        os.getenv("BOT_INVITE_URL", DEFAULT_INVITE_URL).strip() or DEFAULT_INVITE_URL
    )
    terms_url = f"{portfolio_url}/terms-of-service"
    privacy_url = f"{portfolio_url}/privacy-policy"

    status_label = (
        f"online · {guild_count} server{'s' if guild_count != 1 else ''}"
        if guild_count > 0
        else "online"
    )
    year = datetime.now(timezone.utc).year

    if logged_in_user:
        avatar_html = (
            f'<img class="nav-avatar" src="{html.escape(logged_in_avatar)}" alt="">'
            if logged_in_avatar
            else f'<div class="nav-avatar nav-avatar-fallback">{html.escape(logged_in_user[:1].upper())}</div>'
        )
        owner_btn = (
            '<a class="nav-link" href="/admin">Admin</a>'
            if is_owner
            else ""
        )
        nav_right = f"""
        <div class="nav-user">
          <button type="button" class="nav-link" data-pwa-install="1" hidden>Install</button>
          <a class="nav-link" href="/commands">Commands</a>
          <a class="nav-link" href="/servers">Library</a>
          {owner_btn}
          <a class="nav-link" href="{html.escape(invite_url)}" target="_blank" rel="noopener noreferrer">Invite ↗</a>
          <a class="btn btn-sm btn-primary" href="/dashboard">Dashboard →</a>
          <span class="user-chip" title="{html.escape(logged_in_user)}">{avatar_html}<span>{html.escape(logged_in_user)}</span></span>
        </div>
        """
        primary_cta = (
            '<a class="btn btn-lg btn-primary" href="/dashboard">'
            'Open Dashboard →</a>'
        )
    else:
        nav_right = f"""
        <div class="nav-user">
          <button type="button" class="nav-link" data-pwa-install="1" hidden>Install</button>
          <a class="nav-link" href="/commands">Commands</a>
          <a class="nav-link" href="/servers">Library</a>
          <a class="nav-link" href="{html.escape(invite_url)}" target="_blank" rel="noopener noreferrer">Invite ↗</a>
          <a class="btn btn-sm btn-primary" href="/auth/login">{_ICON_DISCORD} Log in</a>
        </div>
        """
        primary_cta = (
            f'<a class="btn btn-lg btn-primary" href="/auth/login">'
            f'{_ICON_DISCORD} Log in with Discord</a>'
        )

    servers_display = _format_count(guild_count) if guild_count > 0 else "Live"
    members_display = _format_count(member_count) if member_count > 0 else "ER:LC"
    ping_display = f"{latency_ms}ms" if (latency_ms is not None and latency_ms > 0) else "Online"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#050507">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="Vector">
  <meta name="description" content="Vector ER:LC Discord Bot & web dashboard — live server telemetry, support tickets, archived transcripts, and browser-based setup.">
  <link rel="manifest" href="/manifest.webmanifest">
  <link rel="icon" type="image/png" sizes="192x192" href="/assets/icon-192.png">
  <link rel="icon" type="image/jpeg" href="/assets/bot-icon.jpg">
  <link rel="apple-touch-icon" sizes="180x180" href="/assets/apple-touch-icon.png">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/static/shared/theme.css?v=5">
  <title>Vector — vector.joeysamf.dev</title>
  <style>{_LANDING_CSS}</style>
</head>
<body data-active-scene="1">
  <div class="scroll-progress" aria-hidden="true">
    <div class="scroll-progress-bar" id="scroll-progress-bar"></div>
  </div>

  <div class="bg-stage" aria-hidden="true"></div>
  <canvas id="landing-stars" class="landing-stars" aria-hidden="true"></canvas>
  <div class="scene-backdrop" aria-hidden="true">
    <div class="scene-orb scene-orb-a"></div>
    <div class="scene-orb scene-orb-b"></div>
  </div>
  <div class="bg-dots" aria-hidden="true"></div>
  <div class="bg-grain" aria-hidden="true"></div>

  <header class="site-nav-wrap">
    <nav class="site-nav" aria-label="Primary">
      <div class="nav-left">
        <a class="brand" href="/">
          <img class="brand-logo" src="/assets/bot-icon.jpg" alt="Vector">
          <span>Vector</span>
        </a>
        <span class="nav-sep" aria-hidden="true"></span>
        <a class="meta-pill" href="{html.escape(portfolio_url)}">← joeysamf.dev</a>
      </div>
      <button type="button" class="nav-menu-btn" data-nav-toggle="1" aria-label="Toggle navigation menu" aria-expanded="false" aria-controls="mobile-nav-menu">
        <span class="nav-menu-bars" aria-hidden="true"><span></span><span></span><span></span></span>
      </button>
      <div class="nav-drawer" id="mobile-nav-menu">
        {nav_right}
        <a class="btn btn-sm btn-ghost nav-mobile-only" href="{html.escape(portfolio_url)}">← joeysamf.dev</a>
      </div>
    </nav>
  </header>

  <aside class="scene-rail" aria-label="Page scenes">
    <div class="scene-rail-track" aria-hidden="true">
      <div class="scene-rail-fill" id="scene-rail-fill"></div>
    </div>
    <button type="button" class="rail-dot is-active" data-scene-jump="scene-intro" aria-label="Jump to Intro">
      <span class="rail-dot-label">01 · Intro</span>
      <span class="rail-dot-pip"></span>
    </button>
    <button type="button" class="rail-dot" data-scene-jump="scene-telemetry" aria-label="Jump to ER:LC Telemetry">
      <span class="rail-dot-label">02 · Telemetry</span>
      <span class="rail-dot-pip"></span>
    </button>
    <button type="button" class="rail-dot" data-scene-jump="scene-tickets" aria-label="Jump to Tickets & Transcripts">
      <span class="rail-dot-label">03 · Tickets</span>
      <span class="rail-dot-pip"></span>
    </button>
    <button type="button" class="rail-dot" data-scene-jump="scene-security" aria-label="Jump to Staff & Security">
      <span class="rail-dot-label">04 · Security</span>
      <span class="rail-dot-pip"></span>
    </button>
    <button type="button" class="rail-dot" data-scene-jump="scene-setup" aria-label="Jump to Web Setup">
      <span class="rail-dot-label">05 · Web Setup</span>
      <span class="rail-dot-pip"></span>
    </button>
    <button type="button" class="rail-dot" data-scene-jump="scene-launch" aria-label="Jump to Launch">
      <span class="rail-dot-label">06 · Launch</span>
      <span class="rail-dot-pip"></span>
    </button>
  </aside>

  <main class="scenes-wrap">
    <!-- SCENE 01: HERO -->
    <section id="scene-intro" class="scene scene-hero" data-scene="1" data-scene-active="true">
      <div class="scene-inner">
        <div class="hero-stage">
          <div class="hero-kicker reveal" style="--d: 0">
            <span class="meta-pill"><span class="status-dot"></span><span id="hero-status-text">{html.escape(status_label)}</span></span>
          </div>

          <div class="hero-avatar-wrap reveal" style="--d: 1">
            <span class="hero-avatar-ring" aria-hidden="true"></span>
            <span class="hero-avatar-ring" aria-hidden="true"></span>
            <img class="hero-avatar" src="/assets/bot-icon.jpg" alt="Vector">
            <span class="hero-avatar-dot" title="Online"></span>
          </div>

          <h1 class="landing-title reveal" style="--d: 2">Vector</h1>
          <p class="landing-sub reveal" style="--d: 3">
            All-in-one ER:LC server management, multi-category support tickets, archived web transcripts,
            staff tools, and a browser-based setup dashboard.
          </p>

          <div class="hero-actions reveal" style="--d: 4">
            {primary_cta}
            <a class="btn btn-lg btn-accent" href="{html.escape(invite_url)}" target="_blank" rel="noopener noreferrer">
              {_ICON_PLUS} Invite Vector
            </a>
            <a class="btn btn-lg btn-ghost" href="{html.escape(portfolio_url)}">
              Portfolio {_ICON_ARROW_UP_RIGHT}
            </a>
          </div>

          <div class="hero-metrics reveal" style="--d: 5">
            <div class="metric-chip" data-spotlight="1">
              <div class="metric-val" id="metric-servers">{html.escape(servers_display)}</div>
              <div class="metric-lbl">Active Servers</div>
            </div>
            <div class="metric-chip" data-spotlight="1">
              <div class="metric-val" id="metric-members">{html.escape(members_display)}</div>
              <div class="metric-lbl">Members Reached</div>
            </div>
            <div class="metric-chip" data-spotlight="1">
              <div class="metric-val" id="metric-ping">{html.escape(ping_display)}</div>
              <div class="metric-lbl">Gateway Status</div>
            </div>
          </div>
        </div>
      </div>

      <div class="scroll-cue" id="scroll-cue" aria-hidden="true">
        <div class="scroll-cue-mouse"><span class="scroll-cue-wheel"></span></div>
        <span>Scroll to explore</span>
      </div>
    </section>

    <!-- SCENE 02: LIVE ER:LC TELEMETRY -->
    <section id="scene-telemetry" class="scene" data-scene="2" aria-label="Live ER:LC Telemetry">
      <div class="scene-inner">
        <div class="scene-grid">
          <div class="scene-copy parallax-slow">
            <div class="scene-tag-row reveal reveal-left" style="--d: 0">
              <span class="scene-num">02 / 06</span>
              <span class="scene-eyebrow">ER:LC Telemetry</span>
            </div>
            <h2 class="scene-title reveal reveal-left" style="--d: 1">
              Live ER:LC Feed &amp; Session Control
            </h2>
            <p class="scene-desc reveal reveal-left" style="--d: 2">
              Real-time player counts, staff-in-game detection, queue tracking, one-click join links,
              SSU/SSV session flows, and live join, kill, command, and mod-call logs streamed straight to Discord.
            </p>
            <div class="feature-chips reveal reveal-left" style="--d: 3">
              <span class="feature-chip"><span class="feature-chip-dot green"></span>SSU / SSV Automation</span>
              <span class="feature-chip"><span class="feature-chip-dot green"></span>Staff-in-Game Detection</span>
              <span class="feature-chip"><span class="feature-chip-dot green"></span>Live Kill &amp; Mod-Call Feed</span>
              <span class="feature-chip"><span class="feature-chip-dot green"></span>One-Click Join Code</span>
            </div>
          </div>

          <div class="parallax-mid">
            <div class="stage-card reveal reveal-right" style="--d: 2" data-spotlight="1" data-tilt="1" aria-hidden="true">
              <div class="stage-bar">
                <span>LIVE SERVER TELEMETRY</span>
                <span class="live-badge"><span class="live-badge-dot"></span>SESSION ONLINE</span>
              </div>

              <div class="mock-stats">
                <div class="mock-stat">
                  <div class="mock-stat-k">Players</div>
                  <div class="mock-stat-v">42 / 60</div>
                </div>
                <div class="mock-stat">
                  <div class="mock-stat-k">Staff Online</div>
                  <div class="mock-stat-v">6 Active</div>
                </div>
                <div class="mock-stat">
                  <div class="mock-stat-k">Join Queue</div>
                  <div class="mock-stat-v">3 Waiting</div>
                </div>
              </div>

              <div class="capacity-wrap">
                <div class="stage-bar">
                  <span>SERVER CAPACITY</span>
                  <span>70%</span>
                </div>
                <div class="capacity-track">
                  <div class="capacity-fill"></div>
                </div>
              </div>

              <div class="feed-list">
                <div class="feed-row reveal" style="--d: 3">
                  <div class="feed-row-main">
                    <span class="feed-tag ok">JOIN</span>
                    <span class="feed-text">Officer_K joined Liberty County</span>
                  </div>
                  <span class="feed-time">just now</span>
                </div>
                <div class="feed-row reveal" style="--d: 4">
                  <div class="feed-row-main">
                    <span class="feed-tag warn">MOD CALL</span>
                    <span class="feed-text">Priority call at Spawn · Claimed by @Alex</span>
                  </div>
                  <span class="feed-time">12s ago</span>
                </div>
                <div class="feed-row reveal" style="--d: 5">
                  <div class="feed-row-main">
                    <span class="feed-tag info">CMD</span>
                    <span class="feed-text">:h SSU Active — Join via #session-status</span>
                  </div>
                  <span class="feed-time">41s ago</span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- SCENE 03: TICKETS & WEB TRANSCRIPTS -->
    <section id="scene-tickets" class="scene" data-scene="3" aria-label="Tickets and Web Transcripts">
      <div class="scene-inner">
        <div class="scene-grid scene-grid-flip">
          <div class="layered-stage parallax-mid" aria-hidden="true">
            <div class="stage-card reveal reveal-left" style="--d: 1" data-spotlight="1">
              <div class="stage-bar">
                <span>TICKET QUEUE</span>
                <span class="pill pill-open">2 Active</span>
              </div>
              <div class="feed-list">
                <div class="feed-row">
                  <div class="feed-row-main">
                    <span class="feed-tag ok">#0142</span>
                    <span class="feed-text">General Support · 24 messages</span>
                  </div>
                  <span class="pill pill-open">Open</span>
                </div>
                <div class="feed-row">
                  <div class="feed-row-main">
                    <span class="feed-tag info">#0089</span>
                    <span class="feed-text">Internal Affairs · Archived</span>
                  </div>
                  <span class="pill pill-accent">Transcript →</span>
                </div>
              </div>
            </div>

            <div class="stage-card transcript-float parallax-float reveal reveal-zoom" style="--d: 3" data-spotlight="1" data-tilt="1">
              <div class="stage-bar">
                <span>ARCHIVED WEB TRANSCRIPT · #ia-0089</span>
                <span class="pill pill-accent">Saved</span>
              </div>
              <div class="chat-msg">
                <div class="chat-av">JM</div>
                <div class="chat-body">
                  <div class="chat-head"><span>JordanM</span><span class="feed-time">14:02</span></div>
                  <div class="chat-text">Submitting clip &amp; report from the highway traffic stop.</div>
                </div>
              </div>
              <div class="chat-msg">
                <div class="chat-av staff">IA</div>
                <div class="chat-body">
                  <div class="chat-head"><span>Capt. Reyes</span><span class="chat-badge">STAFF</span><span class="feed-time">14:04</span></div>
                  <div class="chat-text">Reviewed &amp; resolved. Full log archived to vector.joeysamf.dev.</div>
                </div>
              </div>
            </div>
          </div>

          <div class="scene-copy parallax-slow">
            <div class="scene-tag-row reveal reveal-right" style="--d: 0">
              <span class="scene-num">03 / 06</span>
              <span class="scene-eyebrow">Support &amp; Archives</span>
            </div>
            <h2 class="scene-title reveal reveal-right" style="--d: 1">
              Tickets &amp; Searchable Web Transcripts
            </h2>
            <p class="scene-desc reveal reveal-right" style="--d: 2">
              Deploy multi-category ticket panels with intake modals, role-gated escalations, and clean
              archived web transcripts preserving every message, timestamp, and attachment.
            </p>
            <div class="feature-chips reveal reveal-right" style="--d: 3">
              <span class="feature-chip"><span class="feature-chip-dot indigo"></span>Custom Intake Modals</span>
              <span class="feature-chip"><span class="feature-chip-dot indigo"></span>Role-Gated Escalation</span>
              <span class="feature-chip"><span class="feature-chip-dot indigo"></span>Signed Share Links</span>
              <span class="feature-chip"><span class="feature-chip-dot indigo"></span>Attachment Archiving</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- SCENE 04: STAFF MANAGEMENT & SECURITY -->
    <section id="scene-security" class="scene" data-scene="4" aria-label="Staff Management and Security">
      <div class="scene-inner">
        <div class="scene-grid">
          <div class="scene-copy parallax-slow">
            <div class="scene-tag-row reveal reveal-left" style="--d: 0">
              <span class="scene-num">04 / 06</span>
              <span class="scene-eyebrow">Staff &amp; Security</span>
            </div>
            <h2 class="scene-title reveal reveal-left" style="--d: 1">
              Staff Management &amp; Moderation
            </h2>
            <p class="scene-desc reveal reveal-left" style="--d: 2">
              Run your entire staff roster and server defense from one place without juggling five
              disconnected bots—complete with promotions, infractions, shifts, and anti-raid shields.
            </p>
            <div class="feature-chips reveal reveal-left" style="--d: 3">
              <span class="feature-chip"><span class="feature-chip-dot amber"></span>Promotions &amp; Infractions</span>
              <span class="feature-chip"><span class="feature-chip-dot amber"></span>Mod Scenes &amp; Shifts</span>
              <span class="feature-chip"><span class="feature-chip-dot amber"></span>Anti-Raid Safeguards</span>
              <span class="feature-chip"><span class="feature-chip-dot amber"></span>Audit Trails</span>
            </div>
          </div>

          <div class="parallax-mid">
            <div class="stage-card console-card reveal reveal-right" style="--d: 2" data-spotlight="1" data-tilt="1" aria-hidden="true">
              <div class="console-sheen"></div>
              <div class="stage-bar">
                <span>OPERATIONS &amp; DEFENSE CONSOLE</span>
                <span class="pill pill-open">SHIELD ARMED</span>
              </div>

              <div class="audit-row reveal" style="--d: 3">
                <div>
                  <div class="audit-title">Promotion Issued · @Sgt.Miller</div>
                  <div class="audit-sub">Sergeant → Lieutenant · Role synced automatically</div>
                </div>
                <span class="pill pill-open">Logged</span>
              </div>

              <div class="audit-row reveal" style="--d: 4">
                <div>
                  <div class="audit-title">Active Staff Shifts · 4 On Duty</div>
                  <div class="audit-sub">Avg response 18s · Longest shift 02:14:08</div>
                </div>
                <span class="pill pill-accent">Tracking</span>
              </div>

              <div class="audit-row reveal" style="--d: 5">
                <div>
                  <div class="audit-title">Anti-Raid Guard · Monitoring</div>
                  <div class="audit-sub">0 threats detected · Permission checks enforced</div>
                </div>
                <span class="pill pill-warn">Protected</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- SCENE 05: GUIDED BROWSER SETUP WIZARD -->
    <section id="scene-setup" class="scene" data-scene="5" aria-label="Guided Browser Setup Wizard">
      <div class="scene-inner">
        <div class="scene-grid scene-grid-flip">
          <div class="parallax-mid">
            <div class="stage-card reveal reveal-left" style="--d: 2" data-spotlight="1">
              <div class="browser-chrome">
                <div class="browser-dots" aria-hidden="true"><span></span><span></span><span></span></div>
                <span class="browser-url">vector.joeysamf.dev/setup</span>
                <span class="pill pill-open">Encrypted</span>
              </div>

              <div class="wiz-tabs" role="tablist" aria-label="Setup wizard steps">
                <button type="button" class="wiz-tab is-active" data-wiz-step="0" role="tab" aria-selected="true">1. API Key</button>
                <button type="button" class="wiz-tab" data-wiz-step="1" role="tab" aria-selected="false">2. Channels</button>
                <button type="button" class="wiz-tab" data-wiz-step="2" role="tab" aria-selected="false">3. Embeds</button>
                <button type="button" class="wiz-tab" data-wiz-step="3" role="tab" aria-selected="false">4. Deploy</button>
              </div>

              <div class="wiz-viewport">
                <div class="wiz-panel is-active" data-wiz-panel="0">
                  <div class="stage-bar">
                    <span>ER:LC SERVER API KEY</span>
                    <span class="pill pill-open">Connected ✓</span>
                  </div>
                  <div class="feed-row">
                    <span class="feed-text mono">••••••••••••••••••••••9F4A</span>
                    <span class="feed-tag ok">AES-256</span>
                  </div>
                  <div class="audit-sub">Validated against PRC API · 42 players online</div>
                </div>

                <div class="wiz-panel" data-wiz-panel="1">
                  <div class="stage-bar">
                    <span>CHANNEL ROUTING</span>
                    <span class="pill pill-accent">Auto-Synced</span>
                  </div>
                  <div class="feed-row">
                    <span class="feed-text mono">#session-status</span>
                    <span class="feed-tag info">SSU / Live</span>
                  </div>
                  <div class="feed-row">
                    <span class="feed-text mono">#erlc-logs</span>
                    <span class="feed-tag ok">Joins &amp; Kills</span>
                  </div>
                </div>

                <div class="wiz-panel" data-wiz-panel="2">
                  <div class="stage-bar">
                    <span>LIVE DISCORD EMBED PREVIEW</span>
                    <span class="pill pill-accent">Custom Banner</span>
                  </div>
                  <div class="discord-embed-mock">
                    <div class="discord-embed-title">Liberty County Roleplay · SSU Live</div>
                    <div class="discord-embed-desc">Server is now open! Click below to join immediately.</div>
                  </div>
                </div>

                <div class="wiz-panel" data-wiz-panel="3">
                  <div class="stage-bar">
                    <span>DEPLOYMENT STATUS</span>
                    <span class="pill pill-open">Ready</span>
                  </div>
                  <div class="audit-title">All modules configured &amp; live</div>
                  <div class="audit-sub">Panels deployed · Status ticker active · Transcripts enabled</div>
                </div>
              </div>
            </div>
          </div>

          <div class="scene-copy parallax-slow">
            <div class="scene-tag-row reveal reveal-right" style="--d: 0">
              <span class="scene-num">05 / 06</span>
              <span class="scene-eyebrow">Browser Setup</span>
            </div>
            <h2 class="scene-title reveal reveal-right" style="--d: 1">
              Guided Web Setup Wizard
            </h2>
            <p class="scene-desc reveal reveal-right" style="--d: 2">
              Skip messy slash-command chains. Configure channels, roles, ER:LC keys, and custom
              banners visually in your browser with instant live Discord embed previews.
            </p>
            <div class="feature-chips reveal reveal-right" style="--d: 3">
              <span class="feature-chip"><span class="feature-chip-dot sky"></span>Live Embed Previews</span>
              <span class="feature-chip"><span class="feature-chip-dot sky"></span>Encrypted Key Storage</span>
              <span class="feature-chip"><span class="feature-chip-dot sky"></span>Instant Banner Uploads</span>
              <span class="feature-chip"><span class="feature-chip-dot sky"></span>One-Click Test</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- SCENE 06: 3-STEP LAUNCH & FINALE -->
    <section id="scene-launch" class="scene scene-finale" data-scene="6" aria-label="How it works">
      <div class="scene-inner">
        <div class="finale-head">
          <div class="scene-tag-row reveal" style="--d: 0; justify-content: center; margin-bottom: 14px;">
            <span class="scene-num">06 / 06</span>
            <span class="scene-eyebrow">Workflow</span>
          </div>
          <h2 class="scene-title reveal" style="--d: 1">Up and running in three steps</h2>
        </div>

        <div class="timeline-wrap">
          <div class="timeline-beam" aria-hidden="true">
            <div class="timeline-beam-fill"></div>
          </div>

          <div class="card step-card reveal" style="--d: 1" data-spotlight="1">
            <span class="step-num">01 / INVITE</span>
            <h3 class="step-title">Add to your Discord server</h3>
            <p class="step-desc">
              Authorize Vector with a single click—no manual bot hosting or config files required.
            </p>
          </div>

          <div class="card step-card reveal" style="--d: 2" data-spotlight="1">
            <span class="step-num">02 / WEB SETUP</span>
            <h3 class="step-title">Configure in your browser</h3>
            <p class="step-desc">
              Log in at vector.joeysamf.dev, pick your server, and link ER:LC keys, channels, roles, and banners.
            </p>
          </div>

          <div class="card step-card reveal" style="--d: 3" data-spotlight="1">
            <span class="step-num">03 / LIVE</span>
            <h3 class="step-title">Manage everything in one place</h3>
            <p class="step-desc">
              Track live ER:LC status, handle tickets, review transcripts, and tweak settings anytime.
            </p>
          </div>
        </div>

        <div class="finale-cta reveal reveal-zoom" style="--d: 4" data-spotlight="1">
          <h3>Ready to level up your ER:LC server?</h3>
          <p>
            Invite Vector in seconds and launch your live telemetry, ticket system, and dashboard today.
          </p>
          <div class="hero-actions">
            {primary_cta}
            <a class="btn btn-lg btn-accent" href="{html.escape(invite_url)}" target="_blank" rel="noopener noreferrer">
              {_ICON_PLUS} Invite Vector
            </a>
          </div>
        </div>
      </div>
    </section>
  </main>

  <footer class="site-footer">
    <span>© {year} joeysamf.dev</span>
    <nav class="footer-links" aria-label="Legal">
      <a href="{html.escape(portfolio_url)}">Portfolio</a>
      <a href="{html.escape(terms_url)}">Terms of Service</a>
      <a href="{html.escape(privacy_url)}">Privacy Policy</a>
    </nav>
  </footer>

  <script src="/static/shared/fx.js?v=4" defer></script>
  <script src="/static/shared/landing.js?v=2" defer></script>
</body>
</html>"""
