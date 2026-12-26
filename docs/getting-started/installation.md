# Installation

## With HACS

1. [Open Thermostat Pro Timeline in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=qlerup&repository=thermostat-pro-timeline). For a custom repository, use `https://github.com/qlerup/thermostat-pro-timeline` and select **Integration**.
2. Download the release and restart Home Assistant.
3. Open **Settings → Devices & services → Add integration** and select **Thermostat Pro Timeline**. If it is already configured, continue to the [quick start](quick-start.md).

## From a release ZIP

1. Download **thermostat-pro-timeline-sync.zip** from the [latest release](https://github.com/qlerup/thermostat-pro-timeline/releases/latest).
2. Extract the contents to `config/custom_components/thermostat_timeline/`. The folder should contain `manifest.json` and `www/thermostat-pro-timeline.js`.
3. Restart Home Assistant and add the integration under **Settings → Devices & services**.

## Upgrading from the standalone card

If **Winter/Summer** or room switches disappear, check for two copies of the card. The browser uses whichever loads first. The old card can display a different schedule from the one controlling your heating.

1. In HACS, remove the old dashboard download `lovelace-thermostat-pro-timeline`. Keep the **Thermostat Pro Timeline** integration.
2. In **Settings → Dashboards → Resources**, remove any remaining entry for `/hacsfiles/lovelace-thermostat-pro-timeline/thermostat-pro-timeline.js` or `/local/community/lovelace-thermostat-pro-timeline/thermostat-pro-timeline.js`. Ignore query parameters when comparing paths. For YAML resources, remove the matching entry from your configuration and restart Home Assistant.
3. Keep the bundled resource shown below. Refresh each open dashboard and check the active season and schedule before saving changes.

The integration warns about these legacy paths in **Settings → System → Repairs**. It leaves the old files and resources in place. If you installed a renamed copy manually, check the browser console for a version conflict.

## Dashboard resources

During integration setup, the bundled card is copied to `config/www/thermostat-pro-timeline.js`. Storage-managed dashboards support automatic resource registration. If you manage resources in YAML, include this entry in the Lovelace resource list:

```yaml
- url: /local/thermostat-pro-timeline.js
  type: module
```

If a newly created `www` folder returns a 404, restart Home Assistant and check the resource URL again. Then [add your first room](quick-start.md).
