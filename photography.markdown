---
layout: page
title: Photography Projects
permalink: /photography/
---

<p class="map-link"><a href="{{ '/photography/map/' | relative_url }}">See the photos on a map →</a></p>

<!-- Short intro goes here. Edit freely. -->
My parents always believed that education is the key to a successful life. I remember when my dad took me, as a young kid, to a planetarium, which forever inspired me to try to understand the enigma of space and time relativity. Or when my mom bought me expensive biology textbooks — even when she didn't have a lot herself — because she knew I was deeply interested in understanding how life worked. Because of these educational gifts they had given me, I felt that everything in life could be explained by scientific theories and mathematical equations.

But not everything in life can be explained by logic. Connecting with strangers. Running into them again on the train. Losing friends to distance and time. Losing love to the version of them I wanted. Putting in effort in a relationship even when it feels difficult. These are things no textbook could have ever prepared me for. I take these photos because I don't want to forget — the strangers who felt like old friends, the ordinary days with friends that turned out to matter, and the moments I knew I'd lose the second they were over.

{% assign projects = site.photography | sort: "order" %}

<div class="project-grid">
  {% for project in projects %}
  <a href="{{ project.url | relative_url }}" class="project-card">
    <div class="project-cover">
      <img src="/assets/photography_web/{{ project.data_key }}/600/{{ project.cover }}.webp" alt="{{ project.title }}">
    </div>
    <h2 class="project-title">{{ project.title }}</h2>
    {% if project.blurb %}<p class="project-blurb">{{ project.blurb }}</p>{% endif %}
  </a>
  {% endfor %}
</div>

{% if site.journal_enabled %}
{% assign recent_journal = site.journal | sort: "date" | reverse %}
{% if recent_journal.size > 0 %}
<section class="journal-teaser">
  <div class="journal-teaser-header">
    <h2>Journal</h2>
    <a href="{{ '/photography/journal/' | relative_url }}" class="journal-see-all">See all entries →</a>
  </div>
  <div class="journal-strip">
    {% for entry in recent_journal limit: 3 %}
      {% include journal_card.html entry=entry %}
    {% endfor %}
  </div>
</section>
{% endif %}
{% endif %}

<style>
  .project-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
    gap: 30px;
    margin-top: 40px;
  }

  .project-card {
    display: block;
    color: inherit;
    text-decoration: none;
    border: 1px solid #eee;
    border-radius: 4px;
    overflow: hidden;
    transition: transform 0.15s ease, box-shadow 0.15s ease;
  }

  .project-card:hover {
    transform: translateY(-2px);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.08);
    text-decoration: none;
  }

  .project-cover img {
    width: 100%;
    height: 220px;
    object-fit: cover;
    display: block;
  }

  .project-title {
    margin: 16px 16px 8px;
    font-size: 1.25em;
  }

  .project-blurb {
    margin: 0 16px 16px;
    color: #555;
    font-size: 0.95em;
  }

  .journal-teaser {
    margin-top: 60px;
    padding-top: 40px;
    border-top: 1px solid #eee;
  }

  .journal-teaser-header {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin-bottom: 24px;
  }

  .journal-teaser-header h2 {
    margin: 0;
  }

  .journal-see-all {
    font-size: 0.95em;
  }

  .journal-strip {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 20px;
  }

  .journal-card {
    display: block;
    color: inherit;
    text-decoration: none;
    border: 1px solid #eee;
    border-radius: 4px;
    overflow: hidden;
    transition: transform 0.15s ease, box-shadow 0.15s ease;
  }

  .journal-card:hover {
    transform: translateY(-2px);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.08);
    text-decoration: none;
  }

  .journal-cover img {
    width: 100%;
    height: 160px;
    object-fit: cover;
    display: block;
  }

  .journal-meta {
    padding: 12px 14px;
  }

  .journal-meta time {
    display: block;
    color: #888;
    font-size: 0.85em;
  }

  .journal-card-title {
    display: block;
    font-size: 1em;
    margin-top: 4px;
  }
</style>
