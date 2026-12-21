"""Markup for the owner's analyst view inside the Research tab and for the Settings page.

Every fragment renders only when sign-in is on. The ordinary briefing stays read-only.
"""

ANALYST_TABS = """
  {% if auth_enabled %}
  <div id="research-views" role="group" aria-label="Choose a research view">
    <button type="button" data-view="briefing" aria-pressed="true">Daily briefing</button>
    <button type="button" data-view="analysts" aria-pressed="false">Analysts</button>
  </div>
  {% endif %}
"""

# The page holds one set of controls. analysts.js moves it to Settings and back, so both places share one state.
ANALYST_PANEL = """
  {% if auth_enabled %}
  <div id="analysts" hidden>
    <p>Ask up to six hosted models to comment on the same morning fact sheet. The statistics engine still owns every number and verdict. Nothing here can trade, start a test or change a study. The switches are also in <a href="#settings">Settings</a>.</p>
    <div>
      <div id="analysts-controls" data-token="{{ csrf_token }}">
        <p id="analysts-status" role="status">Checking the analysts…</p>
        <p id="analysts-error" role="alert"></p>
        <section class="card" aria-labelledby="analysts-switches-title">
          <h3 id="analysts-switches-title">Which AI analysts should comment?</h3>
          <div id="analysts-switches"></div>
        </section>
      </div>
    </div>
    <p id="analysts-research-error" role="alert"></p>
    <section class="card" aria-labelledby="analysts-brief-title">
      <h3 id="analysts-brief-title">What did they notice?</h3>
      <div id="analysts-brief"></div>
    </section>
    <section class="card" aria-labelledby="analysts-scores-title">
      <h3 id="analysts-scores-title">How do they compare?</h3>
      <div id="analysts-scores"></div>
    </section>
    <section class="card" aria-labelledby="analysts-queue-title">
      <h3 id="analysts-queue-title">Which ideas deserve a test?</h3>
      <div id="analysts-queue"></div>
    </section>
    <section class="card" aria-labelledby="analysts-paper-title">
      <h3 id="analysts-paper-title">Paper results · Pending</h3>
      <p>No analyst idea has been tested on matched future rounds, so there are no results and no ranking here. The current study picks its own challenger. It would not show which analyst is best.</p>
      <p>A direct contest needs its own reviewed protocol before the first round. It must fix equal slots per analyst, the same future windows after approval, identical paper funding, fills, fees and stress rules, a frozen baseline without AI and separate rules for multiple comparisons. The current study keeps its own statistical budget.</p>
    </section>
  </div>
  {% endif %}
"""

SETTINGS_PAGE = """
{% if auth_enabled %}
<section id="settings" class="glance-section" aria-labelledby="settings-title" hidden>
  <h2 id="settings-title">Settings</h2>
  <p>Turn each AI analyst on or off, pause them all and see what they cost. Research shows the same switches, so a change in one place appears in both.</p>
  <div id="settings-analysts"></div>
  <p><a id="settings-read" href="#research">Read the analysts’ comments in Research →</a></p>
</section>
{% endif %}
"""
