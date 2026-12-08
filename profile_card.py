from __future__ import annotations

import asyncio
import base64
from collections import Counter
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx

from astrbot.api import logger

USER_AGENT = "AstrBot-GitHub-Star-Verify"

# Official GitHub Linguist colors for popular languages.
LANG_COLORS: dict[str, str] = {
    "Python": "#3572A5",
    "JavaScript": "#f1e05a",
    "TypeScript": "#3178c6",
    "Go": "#00ADD8",
    "Rust": "#dea584",
    "C": "#555555",
    "C++": "#f34b7d",
    "C#": "#178600",
    "Java": "#b07219",
    "Kotlin": "#A97BFF",
    "Swift": "#F05138",
    "Vue": "#41b883",
    "Svelte": "#ff3e00",
    "HTML": "#e34c26",
    "CSS": "#563d7c",
    "SCSS": "#c6538c",
    "Shell": "#89e051",
    "PowerShell": "#012456",
    "PHP": "#4F5D95",
    "Ruby": "#701516",
    "Dart": "#00B4AB",
    "Lua": "#000080",
    "Dockerfile": "#384d54",
    "Jupyter Notebook": "#DA5B0B",
    "Makefile": "#427819",
    "Batchfile": "#C1F12E",
    "Zig": "#ec915c",
    "Nix": "#7e7eff",
    "OpenSCAD": "#d4a72c",
    "CMake": "#DA3434",
    "GLSL": "#5686a5",
    "CUDA": "#3A4E3A",
    "Assembly": "#6E4C13",
    "Haskell": "#5e5086",
    "Elixir": "#6e4a7e",
    "Scala": "#c22d40",
}

GITHUB_PROFILE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      background: #eef2f6;
      color: #0f172a;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
      -webkit-font-smoothing: antialiased;
      text-rendering: optimizeLegibility;
    }
    body {
      width: 1280px;
      padding: 28px;
    }
    .card {
      position: relative;
      background: #ffffff;
      border: 1.5px solid #d0d7de;
      border-radius: 26px;
      overflow: hidden;
      box-shadow: 0 16px 40px rgba(15, 23, 42, 0.08);
    }
    .card::before {
      content: "";
      position: absolute;
      inset: 0 0 auto 0;
      height: 210px;
      background:
        radial-gradient(640px 190px at 12% 0%, rgba(59, 130, 246, 0.09), transparent 72%),
        radial-gradient(540px 180px at 88% 0%, rgba(16, 185, 129, 0.08), transparent 74%);
      pointer-events: none;
    }
    .hero {
      position: relative;
      padding: 36px 40px 28px;
      border-bottom: 1.5px solid #e2e8f0;
    }
    .hero-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 28px;
    }
    .identity {
      display: flex;
      align-items: center;
      gap: 24px;
      min-width: 0;
      flex: 1;
    }
    .avatar-wrap {
      position: relative;
      width: 112px;
      height: 112px;
      border-radius: 50%;
      padding: 3px;
      background: linear-gradient(135deg, #3b82f6, #10b981);
      flex-shrink: 0;
    }
    .avatar {
      width: 100%;
      height: 100%;
      border-radius: 50%;
      object-fit: cover;
      display: block;
      background: #f1f5f9;
      border: 3px solid #ffffff;
    }
    .avatar-fallback {
      width: 100%;
      height: 100%;
      border-radius: 50%;
      background: linear-gradient(135deg, #1e293b, #475569);
      border: 3px solid #ffffff;
      color: #ffffff;
      font-size: 44px;
      font-weight: 700;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .id-text {
      min-width: 0;
      flex: 1;
    }
    .name-row {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 14px;
    }
    .name {
      font-size: 36px;
      font-weight: 700;
      line-height: 1.2;
      color: #0f172a;
      letter-spacing: -0.4px;
      word-break: break-word;
    }
    .age-pill {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 15px;
      border-radius: 999px;
      font-size: 17px;
      font-weight: 600;
      background: #ecfdf5;
      color: #047857;
      border: 1.5px solid #a7f3d0;
      white-space: nowrap;
    }
    .age-pill.new-account {
      background: #fffbeb;
      color: #b45309;
      border-color: #fcd34d;
    }
    .age-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: currentColor;
    }
    .login-row {
      display: flex;
      align-items: center;
      gap: 10px;
      margin-top: 8px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 22px;
      color: #475569;
      word-break: break-all;
    }
    .kpi-strip {
      display: flex;
      align-items: center;
      background: #f8fafc;
      border: 1.5px solid #e2e8f0;
      border-radius: 18px;
      padding: 16px 8px;
      flex-shrink: 0;
    }
    .kpi-item {
      padding: 0 24px;
      text-align: center;
      min-width: 112px;
    }
    .kpi-item + .kpi-item {
      border-left: 1.5px solid #e2e8f0;
    }
    .kpi-num {
      font-size: 30px;
      font-weight: 700;
      color: #0f172a;
      font-variant-numeric: tabular-nums;
      line-height: 1.15;
    }
    .kpi-lbl {
      font-size: 16px;
      color: #475569;
      margin-top: 6px;
      white-space: nowrap;
    }
    .bio {
      margin-top: 22px;
      font-size: 21px;
      line-height: 1.55;
      color: #334155;
      word-break: break-word;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }
    .meta-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 12px 26px;
      margin-top: 20px;
      font-size: 18px;
      color: #475569;
    }
    .meta-item {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      max-width: 480px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .meta-item svg {
      flex-shrink: 0;
      color: #64748b;
    }
    .body-section {
      padding: 28px 40px 30px;
    }
    .lang-block {
      margin-bottom: 22px;
      padding: 14px 20px;
      background: #f8fafc;
      border: 1.5px solid #e2e8f0;
      border-radius: 14px;
    }
    .lang-bar {
      display: flex;
      height: 10px;
      border-radius: 999px;
      overflow: hidden;
      background: #e2e8f0;
      gap: 3px;
    }
    .lang-seg {
      height: 100%;
    }
    .lang-legend {
      display: flex;
      flex-wrap: wrap;
      gap: 8px 22px;
      margin-top: 11px;
      font-size: 16.5px;
      font-weight: 500;
      color: #1e293b;
      font-variant-numeric: tabular-nums;
    }
    .lang-legend-item {
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }
    .lang-pct {
      color: #64748b;
      font-weight: 400;
    }
    .section-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 18px;
    }
    .section-title {
      font-size: 22px;
      font-weight: 700;
      color: #0f172a;
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .section-title svg {
      color: #475569;
    }
    .section-badges {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 17px;
      font-weight: 600;
      color: #334155;
      background: #f1f5f9;
      border: 1.5px solid #cbd5e1;
      padding: 5px 14px;
      border-radius: 999px;
      font-variant-numeric: tabular-nums;
    }
    .chip-star {
      color: #9a6700;
      background: #fff8c5;
      border-color: #eed884;
    }
    .repo-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 16px;
    }
    .repo-card {
      position: relative;
      background: #fafbfc;
      border: 1.5px solid #d8dee4;
      border-radius: 16px;
      padding: 20px 22px 18px 24px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      min-height: 146px;
      overflow: hidden;
    }
    .repo-accent {
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 5px;
    }
    .repo-head {
      display: flex;
      align-items: center;
      gap: 9px;
      margin-bottom: 9px;
    }
    .repo-head svg {
      flex-shrink: 0;
      color: #475569;
    }
    .repo-name {
      font-size: 21px;
      font-weight: 600;
      color: #0969da;
      word-break: break-all;
      line-height: 1.25;
    }
    .tag {
      font-size: 14px;
      font-weight: 600;
      color: #475569;
      background: #eef2f6;
      border: 1px solid #cbd5e1;
      border-radius: 999px;
      padding: 2px 10px;
      flex-shrink: 0;
      line-height: 1.3;
    }
    .repo-desc {
      font-size: 18px;
      color: #475569;
      line-height: 1.48;
      margin-bottom: 14px;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }
    .repo-desc.muted {
      color: #94a3b8;
    }
    .repo-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      font-size: 16.5px;
      color: #475569;
      font-variant-numeric: tabular-nums;
    }
    .foot-left {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 16px;
    }
    .foot-item {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .foot-item.star-lit {
      color: #9a6700;
      font-weight: 600;
    }
    .lang-dot {
      width: 12px;
      height: 12px;
      border-radius: 50%;
      display: inline-block;
      flex-shrink: 0;
    }
    .repo-date {
      color: #64748b;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 15.5px;
      flex-shrink: 0;
    }
    .empty {
      border: 1.5px dashed #cbd5e1;
      border-radius: 16px;
      background: #f8fafc;
      padding: 46px 24px;
      text-align: center;
      color: #64748b;
      font-size: 20px;
    }
    .footer {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 16px 40px;
      background: #f8fafc;
      border-top: 1.5px solid #e2e8f0;
      font-size: 16.5px;
      color: #64748b;
    }
    .footer-url {
      display: inline-flex;
      align-items: center;
      gap: 9px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      color: #334155;
      font-weight: 500;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="hero">
      <div class="hero-top">
        <div class="identity">
          <div class="avatar-wrap">
            {% if avatar_data_uri %}
            <img class="avatar" src="{{ avatar_data_uri }}" />
            {% else %}
            <div class="avatar-fallback">{{ user.initial }}</div>
            {% endif %}
          </div>
          <div class="id-text">
            <div class="name-row">
              <div class="name">{{ user.name or user.login }}</div>
              {% if user.age_label %}
              <span class="age-pill {% if user.is_new_account %}new-account{% endif %}">
                <span class="age-dot"></span>{{ user.age_label }}
              </span>
              {% endif %}
            </div>
            <div class="login-row">@{{ user.login }}</div>
          </div>
        </div>
        <div class="kpi-strip">
          <div class="kpi-item">
            <div class="kpi-num">{{ user.public_repos_fmt }}</div>
            <div class="kpi-lbl">公开仓库</div>
          </div>
          <div class="kpi-item">
            <div class="kpi-num">{{ user.followers_fmt }}</div>
            <div class="kpi-lbl">关注者</div>
          </div>
          <div class="kpi-item">
            <div class="kpi-num">{{ user.following_fmt }}</div>
            <div class="kpi-lbl">正在关注</div>
          </div>
        </div>
      </div>

      {% if user.bio %}
      <div class="bio">{{ user.bio }}</div>
      {% endif %}

      <div class="meta-strip">
        {% if user.created_date %}
        <div class="meta-item">
          <svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor"><path d="M4.75 0a.75.75 0 0 1 .75.75V2h5V.75a.75.75 0 0 1 1.5 0V2h1.25c.966 0 1.75.784 1.75 1.75v10.5A1.75 1.75 0 0 1 13.25 16H2.75A1.75 1.75 0 0 1 1 14.25V3.75C1 2.784 1.784 2 2.75 2H4V.75A.75.75 0 0 1 4.75 0ZM2.5 7.5v6.75c0 .138.112.25.25.25h10.5a.25.25 0 0 0 .25-.25V7.5Z"/></svg>
          <span>注册于 {{ user.created_date }}</span>
        </div>
        {% endif %}
        {% if user.company %}
        <div class="meta-item">
          <svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor"><path d="M1.75 16A1.75 1.75 0 0 1 0 14.25V1.75C0 .784.784 0 1.75 0h8.5C11.216 0 12 .784 12 1.75v12.5c0 .085-.006.168-.018.25h2.268a.25.25 0 0 0 .25-.25V8.285a.25.25 0 0 0-.111-.208l-1.055-.703a.749.749 0 1 1 .832-1.248l1.055.703c.487.325.779.871.779 1.456v5.965A1.75 1.75 0 0 1 14.25 16h-3.5a.766.766 0 0 1-.197-.026c-.099.017-.2.026-.303.026h-3a.75.75 0 0 1-.75-.75V14h-1v1.25a.75.75 0 0 1-.75.75Zm-.25-1.75c0 .138.112.25.25.25H4v-1.25a.75.75 0 0 1 .75-.75h2.5a.75.75 0 0 1 .75.75v1.25h2.25a.25.25 0 0 0 .25-.25V1.75a.25.25 0 0 0-.25-.25h-8.5a.25.25 0 0 0-.25.25Z"/></svg>
          <span>{{ user.company }}</span>
        </div>
        {% endif %}
        {% if user.location %}
        <div class="meta-item">
          <svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor"><path d="m12.596 11.596-3.535 3.536a1.5 1.5 0 0 1-2.122 0l-3.535-3.536a6.5 6.5 0 1 1 9.192-9.193 6.5 6.5 0 0 1 0 9.193Zm-1.06-8.132v-.001a5 5 0 1 0-7.072 7.072L8 14.07l3.536-3.534a5 5 0 0 0 0-7.072ZM8 9a2 2 0 1 1-.001-3.999A2 2 0 0 1 8 9Z"/></svg>
          <span>{{ user.location }}</span>
        </div>
        {% endif %}
        {% if user.blog %}
        <div class="meta-item">
          <svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor"><path d="m7.775 3.275 1.25-1.25a3.5 3.5 0 1 1 4.95 4.95l-2.5 2.5a3.5 3.5 0 0 1-4.95 0 .751.751 0 0 1 .018-1.042.751.751 0 0 1 1.042-.018 1.998 1.998 0 0 0 2.83 0l2.5-2.5a2.002 2.002 0 0 0-2.83-2.83l-1.25 1.25a.751.751 0 0 1-1.042-.018.751.751 0 0 1-.018-1.042Zm-4.69 9.64a1.998 1.998 0 0 0 2.83 0l1.25-1.25a.751.751 0 0 1 1.042.018.751.751 0 0 1 .018 1.042l-1.25 1.25a3.5 3.5 0 1 1-4.95-4.95l2.5-2.5a3.5 3.5 0 0 1 4.95 0 .751.751 0 0 1-.018 1.042.751.751 0 0 1-1.042.018 1.998 1.998 0 0 0-2.83 0l-2.5 2.5a1.998 1.998 0 0 0 0 2.83Z"/></svg>
          <span>{{ user.blog }}</span>
        </div>
        {% endif %}
      </div>
    </div>

    <div class="body-section">
      {% if lang_stats %}
      <div class="lang-block">
        <div class="lang-bar">
          {% for item in lang_stats %}
          <div class="lang-seg" style="width:{{ item.pct }}%;background:{{ item.color }};"></div>
          {% endfor %}
        </div>
        <div class="lang-legend">
          {% for item in lang_stats %}
          <span class="lang-legend-item">
            <span class="lang-dot" style="background:{{ item.color }};"></span>
            <span>{{ item.name }}</span>
            <span class="lang-pct">{{ item.pct }}%</span>
          </span>
          {% endfor %}
        </div>
      </div>
      {% endif %}

      <div class="section-head">
        <div class="section-title">
          <svg viewBox="0 0 16 16" width="20" height="20" fill="currentColor"><path d="M2 2.5A2.5 2.5 0 0 1 4.5 0h8.75a.75.75 0 0 1 .75.75v12.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1 0-1.5h1.75v-2h-8a1 1 0 0 0-.714 1.7.75.75 0 1 1-1.072 1.05A2.495 2.495 0 0 1 2 11.5Zm10.5-1h-8a1 1 0 0 0-1 1v6.708A2.486 2.486 0 0 1 4.5 9h8Z"/></svg>
          <span>近期活跃仓库</span>
        </div>
        <div class="section-badges">
          {% if recent_stars_total > 0 %}
          <span class="chip chip-star">
            <svg viewBox="0 0 16 16" width="15" height="15" fill="currentColor"><path d="M8 .25a.75.75 0 0 1 .673.418l1.882 3.815 4.21.612a.75.75 0 0 1 .416 1.279l-3.046 2.97.719 4.192a.751.751 0 0 1-1.088.791L8 12.347l-3.766 1.98a.75.75 0 0 1-1.088-.79l.72-4.194L.818 6.374a.75.75 0 0 1 .416-1.28l4.21-.611L7.327.668A.75.75 0 0 1 8 .25Z"/></svg>
            <span>{{ recent_stars_fmt }}</span>
          </span>
          {% endif %}
          <span class="chip">共 {{ user.public_repos_fmt }} 仓</span>
        </div>
      </div>

      {% if repos %}
      <div class="repo-grid">
        {% for r in repos %}
        <div class="repo-card">
          {% if r.language %}
          <div class="repo-accent" style="background:{{ r.lang_color }};"></div>
          {% endif %}
          <div>
            <div class="repo-head">
              <svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor"><path d="M2 2.5A2.5 2.5 0 0 1 4.5 0h8.75a.75.75 0 0 1 .75.75v12.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1 0-1.5h1.75v-2h-8a1 1 0 0 0-.714 1.7.75.75 0 1 1-1.072 1.05A2.495 2.495 0 0 1 2 11.5Zm10.5-1h-8a1 1 0 0 0-1 1v6.708A2.486 2.486 0 0 1 4.5 9h8Z"/></svg>
              <span class="repo-name">{{ r.name }}</span>
              {% if r.fork %}<span class="tag">Fork</span>{% endif %}
            </div>
            <div class="repo-desc {% if not r.description %}muted{% endif %}">{{ r.description or "暂无简介" }}</div>
          </div>
          <div class="repo-foot">
            <div class="foot-left">
              {% if r.language %}
              <span class="foot-item"><span class="lang-dot" style="background:{{ r.lang_color }};"></span>{{ r.language }}</span>
              {% endif %}
              <span class="foot-item {% if r.stars > 0 %}star-lit{% endif %}">
                <svg viewBox="0 0 16 16" width="15" height="15" fill="currentColor"><path d="M8 .25a.75.75 0 0 1 .673.418l1.882 3.815 4.21.612a.75.75 0 0 1 .416 1.279l-3.046 2.97.719 4.192a.751.751 0 0 1-1.088.791L8 12.347l-3.766 1.98a.75.75 0 0 1-1.088-.79l.72-4.194L.818 6.374a.75.75 0 0 1 .416-1.28l4.21-.611L7.327.668A.75.75 0 0 1 8 .25Z"/></svg>
                <span>{{ r.stars_fmt }}</span>
              </span>
              {% if r.forks > 0 %}
              <span class="foot-item">
                <svg viewBox="0 0 16 16" width="15" height="15" fill="currentColor"><path d="M5 5.372v.878c0 .414.336.75.75.75h4.5a.75.75 0 0 0 .75-.75v-.878a2.25 2.25 0 1 1 1.5 0v.878a2.25 2.25 0 0 1-2.25 2.25h-1.5v2.128a2.251 2.251 0 1 1-1.5 0V8.5h-1.5A2.25 2.25 0 0 1 3.5 6.25v-.878a2.25 2.25 0 1 1 1.5 0ZM5 3.25a.75.75 0 1 0-1.5 0 .75.75 0 0 0 1.5 0Zm6.75.75a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Zm-3 8.75a.75.75 0 1 0-1.5 0 .75.75 0 0 0 1.5 0Z"/></svg>
                <span>{{ r.forks_fmt }}</span>
              </span>
              {% endif %}
            </div>
            <span class="repo-date">{{ r.updated_date }}</span>
          </div>
        </div>
        {% endfor %}
      </div>
      {% else %}
      <div class="empty">该账号暂无公开仓库</div>
      {% endif %}
    </div>

    <div class="footer">
      <div class="footer-url">
        <svg viewBox="0 0 16 16" width="18" height="18" fill="currentColor"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"/></svg>
        <span>github.com/{{ user.login }}</span>
      </div>
      <span>GitHub Profile</span>
    </div>
  </div>
</body>
</html>
"""


def _github_headers(github_token: str = "") -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    return headers


def _format_count(n: int) -> str:
    """Format large integer counters cleanly for visual cards (e.g. 257.7k, 2,546)."""
    if n >= 100_000:
        return f"{n / 1000:.0f}k"
    if n >= 10_000:
        return f"{n / 1000:.1f}k"
    if n >= 1_000:
        return f"{n:,}"
    return str(n)


def _format_account_age(created_at_iso: str) -> tuple[str, bool]:
    """Return (concise Chinese account age label, is_new_account < 30 days)."""
    if not created_at_iso:
        return "", False
    try:
        dt = datetime.fromisoformat(created_at_iso.replace("Z", "+00:00"))
        days = max(0, (datetime.now(timezone.utc) - dt).days)
        if days < 30:
            return f"新号 · {days} 天", True
        if days < 365:
            return f"注册 {max(1, days // 30)} 个月", False
        years = days // 365
        return f"注册 {years} 年", False
    except Exception:
        return "", False


def _compute_language_stats(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute top language share percentages across fetched repositories."""
    counts = Counter(r["language"] for r in repos if r.get("language"))
    total = sum(counts.values())
    if not total:
        return []
    top = counts.most_common(5)
    stats: list[dict[str, Any]] = []
    remaining = 100
    for idx, (lang, cnt) in enumerate(top):
        if idx == len(top) - 1:
            pct = max(1, remaining)
        else:
            pct = max(1, round(cnt * 100 / total))
            remaining = max(0, remaining - pct)
        stats.append(
            {
                "name": lang,
                "pct": pct,
                "color": LANG_COLORS.get(lang, "#8b949e"),
            }
        )
    return stats


async def _fetch_avatar_data_uri(
    http_client: httpx.AsyncClient, avatar_url: str
) -> str:
    if not avatar_url:
        return ""
    sep = "&" if "?" in avatar_url else "?"
    # Request 256px avatar for crisp 2x supersampled rendering on the 112px frame.
    url = f"{avatar_url}{sep}s=256"
    try:
        resp = await http_client.get(url, timeout=6.0, follow_redirects=True)
        if resp.status_code == 200 and resp.content:
            ctype = resp.headers.get("content-type", "image/png").split(";")[0].strip()
            if not ctype.startswith("image/"):
                ctype = "image/png"
            b64 = base64.b64encode(resp.content).decode("ascii")
            return f"data:{ctype};base64,{b64}"
    except Exception as e:
        logger.debug(f"[GitHub Star Verify] 拉取头像失败: {e}")
    return ""


async def fetch_github_profile_data(
    http_client: httpx.AsyncClient, username: str, github_token: str = ""
) -> dict[str, Any] | None:
    """Fetch public GitHub profile and recent repos for preview rendering."""
    headers = _github_headers(github_token)
    try:
        user_resp = await http_client.get(
            f"https://api.github.com/users/{username}",
            headers=headers,
            timeout=8.0,
        )
    except Exception as e:
        logger.warning(f"[GitHub Star Verify] 拉取 GitHub 主页资料失败: {e}")
        return None

    if user_resp.status_code == 404:
        return {"exists": False}
    if user_resp.status_code != 200:
        logger.warning(
            f"[GitHub Star Verify] GitHub 用户资料 API 返回 {user_resp.status_code}"
        )
        return None

    user_json = user_resp.json()
    avatar_url = str(user_json.get("avatar_url") or "")

    async def _fetch_repos() -> list[dict[str, Any]]:
        try:
            r_resp = await http_client.get(
                f"https://api.github.com/users/{username}/repos",
                headers=headers,
                params={"sort": "updated", "per_page": 6},
                timeout=8.0,
            )
            if r_resp.status_code == 200:
                items = r_resp.json()
                if isinstance(items, list):
                    result = []
                    for it in items[:6]:
                        if not isinstance(it, dict):
                            continue
                        lang = str(it.get("language") or "")
                        stars = int(it.get("stargazers_count") or 0)
                        forks = int(it.get("forks_count") or 0)
                        activity_ts = str(
                            it.get("pushed_at") or it.get("updated_at") or ""
                        )[:10]
                        result.append(
                            {
                                "name": str(it.get("name") or "")[:34],
                                "description": str(it.get("description") or "")[:96],
                                "language": lang,
                                "lang_color": LANG_COLORS.get(lang, "#6e7681"),
                                "stars": stars,
                                "stars_fmt": _format_count(stars),
                                "forks": forks,
                                "forks_fmt": _format_count(forks),
                                "fork": bool(it.get("fork")),
                                "updated_date": activity_ts,
                            }
                        )
                    return result
        except Exception as e:
            logger.debug(f"[GitHub Star Verify] 拉取用户仓库列表失败: {e}")
        return []

    repos, avatar_data_uri = await asyncio.gather(
        _fetch_repos(),
        _fetch_avatar_data_uri(http_client, avatar_url),
    )

    login = str(user_json.get("login") or username)
    created_at_raw = str(user_json.get("created_at") or "")
    age_label, is_new_account = _format_account_age(created_at_raw)
    recent_stars_total = sum(r["stars"] for r in repos)
    lang_stats = _compute_language_stats(repos)

    public_repos = int(user_json.get("public_repos") or 0)
    followers = int(user_json.get("followers") or 0)
    following = int(user_json.get("following") or 0)

    return {
        "exists": True,
        "user": {
            "login": login,
            "initial": login[:1].upper() or "G",
            "name": str(user_json.get("name") or ""),
            "bio": str(user_json.get("bio") or "")[:160],
            "company": str(user_json.get("company") or "")[:55],
            "location": str(user_json.get("location") or "")[:55],
            "blog": str(user_json.get("blog") or "")[:70],
            "public_repos": public_repos,
            "public_repos_fmt": _format_count(public_repos),
            "followers": followers,
            "followers_fmt": _format_count(followers),
            "following": following,
            "following_fmt": _format_count(following),
            "created_date": created_at_raw[:10],
            "age_label": age_label,
            "is_new_account": is_new_account,
        },
        "repos": repos,
        "lang_stats": lang_stats,
        "recent_stars_total": recent_stars_total,
        "recent_stars_fmt": _format_count(recent_stars_total),
        "avatar_data_uri": avatar_data_uri,
    }


async def _fetch_opengraph_fallback(
    http_client: httpx.AsyncClient, username: str
) -> bytes | None:
    try:
        resp = await http_client.get(
            f"https://opengraph.githubassets.com/1/{username}",
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        ctype = resp.headers.get("content-type", "")
        if resp.status_code == 200 and ctype.startswith("image/") and resp.content:
            return resp.content
    except Exception as e:
        logger.debug(f"[GitHub Star Verify] 拉取 OpenGraph 预览图失败: {e}")
    return None


def _trim_excess_margin(image_bytes: bytes, padding: int = 24) -> bytes:
    """Trim excess solid viewport background around the rendered card and save crisp PNG."""
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return image_bytes

    try:
        with Image.open(BytesIO(image_bytes)) as raw_img:
            img = raw_img.convert("RGB")
            w, h = img.size
            if w <= 2 or h <= 2:
                return image_bytes

            bg_color = img.getpixel((w - 1, h - 1))
            bg = Image.new("RGB", (w, h), bg_color)
            diff = ImageChops.difference(img, bg)
            mask = diff.convert("L").point(lambda p: 255 if p > 6 else 0)
            bbox = mask.getbbox()
            if not bbox:
                return image_bytes

            left, top, right, bottom = bbox
            crop_box = (
                max(0, left - padding),
                max(0, top - padding),
                min(w, right + padding),
                min(h, bottom + padding),
            )
            cropped = img if crop_box == (0, 0, w, h) else img.crop(crop_box)
            out = BytesIO()
            cropped.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception as e:
        logger.debug(f"[GitHub Star Verify] 裁剪预览图留白失败，使用原图: {e}")
        return image_bytes


async def render_profile_preview(
    star_plugin: Any,
    http_client: httpx.AsyncClient,
    username: str,
    github_token: str = "",
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Render a crisp high-res GitHub profile preview image (HTML->PNG with JPEG/OpenGraph fallbacks)."""
    profile = await fetch_github_profile_data(http_client, username, github_token)
    if profile is not None and profile.get("exists") is False:
        return None, profile

    if profile and profile.get("exists") and hasattr(star_plugin, "html_render"):
        # Prefer lossless PNG for razor-sharp UI typography; fall back to high-quality JPEG if endpoint rejects PNG.
        render_option_candidates = [
            {"full_page": True, "type": "png", "quality": None},
            {"full_page": True, "type": "jpeg", "quality": 95},
        ]
        for render_opts in render_option_candidates:
            try:
                rendered = await star_plugin.html_render(
                    GITHUB_PROFILE_HTML,
                    profile,
                    return_url=False,
                    options=render_opts,
                )
                if isinstance(rendered, str) and rendered:
                    if rendered.startswith(("http://", "https://")):
                        img_resp = await http_client.get(rendered, timeout=10.0)
                        if img_resp.status_code == 200 and img_resp.content:
                            return _trim_excess_margin(img_resp.content), profile
                    else:
                        path = Path(rendered)
                        if path.is_file():
                            return _trim_excess_margin(path.read_bytes()), profile
            except Exception as e:
                logger.warning(
                    f"[GitHub Star Verify] html_render ({render_opts.get('type')}) 渲染失败: {e}"
                )

    og_bytes = await _fetch_opengraph_fallback(http_client, username)
    return og_bytes, profile
