/* Template descriptions and starting teams reflect the GrokPot starter catalogue. */
const starters = {
  "website": {
    "title": "Website",
    "icon": "◫",
    "description": "Build and ship a website or web app with source control, testing and previews.",
    "team": [
      {
        "name": "Web Engineer",
        "role": "Lead"
      },
      {
        "name": "QA & Release",
        "role": "Specialist"
      }
    ],
    "deliverables": [
      "Working responsive site",
      "Automated checks",
      "Preview deployment and hand-off"
    ],
    "note": "GitHub and Vercel setup can be connected as part of the project flow."
  },
  "software": {
    "title": "Software product",
    "icon": "⌘",
    "description": "Create an application, service, CLI or library with implementation and independent verification.",
    "team": [
      {
        "name": "Product Engineer",
        "role": "Lead"
      },
      {
        "name": "QA Engineer",
        "role": "Specialist"
      }
    ],
    "deliverables": [
      "Runnable product",
      "Automated tests",
      "Setup and release documentation"
    ],
    "note": "Bring an existing repository or define a new product with a focused team."
  },
  "research": {
    "title": "Research report",
    "icon": "⌕",
    "description": "Investigate a question, verify sources and turn the findings into a useful report.",
    "team": [
      {
        "name": "Research Lead",
        "role": "Lead"
      },
      {
        "name": "Report Editor",
        "role": "Specialist"
      }
    ],
    "deliverables": [
      "Source-backed findings",
      "Decision-ready report",
      "Caveats and open questions"
    ],
    "note": "Define your question, audience, and evidence requirements in the project brief."
  },
  "content": {
    "title": "Content campaign",
    "icon": "✎",
    "description": "Research an audience and produce coordinated, channel-ready content.",
    "team": [
      {
        "name": "Content Strategist",
        "role": "Lead"
      },
      {
        "name": "Content Writer",
        "role": "Specialist"
      }
    ],
    "deliverables": [
      "Audience and message brief",
      "Channel-ready drafts",
      "Publishing checklist"
    ],
    "note": "Give the team your audience, channels, and voice to shape the campaign."
  },
  "video": {
    "title": "Video creation",
    "icon": "▷",
    "description": "Plan, script and produce videos for YouTube, short-form channels or other destinations.",
    "team": [
      {
        "name": "Video Producer",
        "role": "Lead"
      }
    ],
    "deliverables": [
      "Script and storyboard",
      "Edited video and captions, when production tools are available",
      "Thumbnail, publishing copy and delivery checklist"
    ],
    "note": "Video rendering and publishing depend on the production tools and connected accounts available."
  },
  "data": {
    "title": "Data analysis",
    "icon": "▥",
    "description": "Clean and analyse data, reproduce the numbers and communicate the result.",
    "team": [
      {
        "name": "Data Analyst",
        "role": "Lead"
      },
      {
        "name": "Analysis Reviewer",
        "role": "Specialist"
      }
    ],
    "deliverables": [
      "Reproducible analysis",
      "Charts or tables",
      "Findings with limitations"
    ],
    "note": "Provide your data and the decision the analysis should support."
  },
  "automation": {
    "title": "Recurring automation",
    "icon": "↻",
    "description": "Build a reliable recurring workflow with monitoring, clear failures and ownership.",
    "team": [
      {
        "name": "Automation Engineer",
        "role": "Lead"
      },
      {
        "name": "Automation Operator",
        "role": "Specialist"
      }
    ],
    "deliverables": [
      "Working automation",
      "Schedule or trigger",
      "Failure and recovery runbook"
    ],
    "note": "Describe the trigger and desired action; service access and schedule setup may be needed."
  }
};
const templateButtons = [...document.querySelectorAll('[data-template]')];
for (const button of templateButtons) {
  button.addEventListener('click', () => {
    const starter = starters[button.dataset.template];
    if (!starter) return;
    for (const item of templateButtons) item.setAttribute('aria-pressed', String(item === button));
    document.getElementById('starter-icon').textContent = starter.icon;
    document.getElementById('starter-title').textContent = starter.title;
    document.getElementById('starter-description').textContent = starter.description;
    document.getElementById('starter-note').textContent = starter.note;
    document.getElementById('starter-team').replaceChildren(...starter.team.map(agent => {
      const item = document.createElement('span');
      item.append(document.createTextNode(agent.name + ' '));
      const role = document.createElement('small');
      role.textContent = agent.role;
      item.append(role);
      return item;
    }));
    document.getElementById('starter-deliverables').replaceChildren(...starter.deliverables.map(text => {
      const item = document.createElement('li');
      item.textContent = text;
      return item;
    }));
  });
}
