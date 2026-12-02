# Amazon Order Status for Home Assistant

Amazon Order Status tracks your Amazon orders in Home Assistant by reading the order emails Amazon sends you. It connects to your mailbox over IMAP, recognises "Ordered", "Shipped", "Out for delivery" and "Delivered" emails, and exposes the orders in each state as sensors, with a link to each order's tracking page.

Email is used because Amazon has no public API for order tracking.

## Features

* Tracks order status from Amazon's order emails (amazon.com, plus UK "Dispatched" wording; German and French subjects are supported on a best-effort basis).
* Only reads mail sent from Amazon addresses. Mail from other senders is never opened, tracked or marked as read.
* Light on your mail server: after the first scan, each check only looks at messages that arrived since the last one, and only downloads the body of Amazon order emails.
* Sensors keep their last values if the mail server is unreachable.
* Fires an event when an order changes status, for notifications and automations.
* Optional marking of processed order emails as read.
* Configurable retention for delivered orders and automatic clean-up of orders that never get a "Delivered" email.
* Everything is configured from the Home Assistant UI, including changing your password later.

## Installation

### HACS (custom repository)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=koconnorgit&repository=ha-amazon-order-status&category=integration)

Or:

* Open HACS in Home Assistant.
* Click the three dots menu (top right) and select **Custom repositories**.
* Enter `koconnorgit/ha-amazon-order-status` for Repository and **Integration** for Category, then click **Add**.
* Search for "Amazon Order Status" and install it.
* Restart Home Assistant.

### Manual

Download the latest release from https://github.com/koconnorgit/ha-amazon-order-status/releases/latest and copy the `custom_components/amazon_order_status` folder into your Home Assistant `custom_components` directory, then restart Home Assistant.

## Setup

* Go to **Settings → Devices & Services → Add Integration**.
* Search for **Amazon Order Status**.
* Enter your IMAP server, port, the email address or username you log in with, and your password.

Some providers (Gmail, iCloud, Yahoo) require an app password instead of your normal password. For Google see https://support.google.com/accounts/answer/185833.

The first time it runs, the integration scans the last 14 days of mail in the folder. This happens in the background, so setup finishes straight away and the sensors fill in when the scan completes. After that, each check only looks at mail that arrived since the previous check.

Only one mailbox can be configured.

## Options

Open the integration and choose **Configure** to change these at any time.

| Option | Description | Default |
|---|---|---|
| Check for new mail every | How often the mailbox is checked, in minutes. | 5 |
| Keep delivered orders for | Days a delivered order stays in the Delivered sensor. | 30 |
| Remove undelivered orders with no update after | Days after which an order that has not been delivered and has had no new email is dropped. Covers cancelled orders and deliveries Amazon never confirms. Set to 0 to keep them until you purge them. | 30 |
| Mark processed order emails as read | Marks Amazon order emails as read once processed. Other mail is never touched. | On |
| Folder | Folder to read instead of the inbox. Some providers need a path such as `INBOX/Amazon`. Changing it rescans the last 14 days of the new folder. | Inbox |
| Additional trusted senders | Addresses or domains, separated by commas, to accept order emails from in addition to Amazon. Use this if Amazon emails are forwarded to this mailbox from another account. | Empty |

To change the server, port, username or password, open the integration's three dots menu and choose **Reconfigure**. If the mail server starts rejecting your password, Home Assistant asks for the new one.

## Sensors

The integration creates five sensors:

* `sensor.amazon_orders_ordered`
* `sensor.amazon_orders_shipped`
* `sensor.amazon_orders_out_for_delivery`
* `sensor.amazon_orders_delivered`
* `sensor.amazon_orders_last_updated`

`sensor.amazon_orders_last_updated` is the time of the last successful mailbox check. If the mail server is unreachable the other sensors keep their last values, and this timestamp shows how old they are.

The state of each of the other four is the number of orders in that status. Each has an `orders` attribute, a list with one entry per order:

* `order_id` - the Amazon order number
* `subject` - the subject line of the latest email for the order, for example "Shipped 1 item: Pet Supplies"
* `updated` - when that email was sent, as an ISO timestamp
* `tracking_url` - link to the Amazon tracking page (or the order page before it ships)

The `orders` attribute is not stored in the recorder database.

Example markdown card for `sensor.amazon_orders_ordered`:

```
Amazon Orders – Ordered
{% set orders = state_attr('sensor.amazon_orders_ordered', 'orders') or [] %}
{% for data in orders %}
- **Item:** {{ data.subject }}
  - Updated: {{ data.updated | as_timestamp | timestamp_custom('%b %d at %I:%M %p') }}
  - [Track Package]({{ data.tracking_url }})
{% else %}
_No orders in this state._
{% endfor %}
```

## Events

When an order is first seen or changes status, the integration fires `amazon_order_status_changed` with:

* `order_id`
* `old_status` - empty for a newly seen order
* `new_status` - `Ordered`, `Shipped`, `Out for delivery` or `Delivered`
* `subject`
* `tracking_url`
* `updated`

Events are not fired for orders found during the first scan of a mailbox.

Example: notify when a package is delivered.

```
alias: Amazon package delivered
triggers:
  - trigger: event
    event_type: amazon_order_status_changed
    event_data:
      new_status: Delivered
actions:
  - action: notify.notify
    data:
      title: Amazon package delivered
      message: "{{ trigger.event.data.subject }}"
```

## Removing an order

Orders are removed automatically (see Options), but you can also remove one by hand with the `amazon_order_status.purge_order` action, passing its `order_id`. The action reports an error if that order is not being tracked.

It can be called from Developer Tools, or from a dashboard using a helper and a script.

Create a helper:
* Go to Settings > Devices & Services > Helpers
* Click Create Helper
* Select "Text"
* Name: amazon_order_purge_id
* Click Create

Then create a script:
* Go to Settings > Automations & scenes > Scripts
* Click Create script
* Click Create new script
* Click the 3 dots in the upper right > Edit in YAML
* Paste the following:
```
sequence:
  - action: amazon_order_status.purge_order
    data:
      order_id: "{{ states('input_text.amazon_order_purge_id') }}"
alias: Purge Amazon Order
description: ""
```
* Click Save.

You can then leverage the helper and script in a dashboard to purge orders by order ID.  Here's a sample set of buttons:
```
  - type: horizontal-stack
    cards:
      - type: entities
        entities:
          - entity: input_text.amazon_order_purge_id
            name: Order ID to purge
            secondary_info: none
      - show_name: true
        show_icon: true
        type: button
        name: Purge order
        icon: mdi:delete
        tap_action:
          action: perform-action
          perform_action: script.purge_amazon_order
        hold_action:
          action: none
        show_state: false
        icon_height: 20px
```

Here is a complete Mushroom Card template stack, including more attractive widgets and UI for pasting order IDs and purging orders as needed:
```
type: vertical-stack
cards:
  - type: conditional
    conditions:
      - entity: sensor.amazon_orders_ordered
        state_not: "0"
    card:
      type: markdown
      title: 🟡 Ordered
      content: >
        {% for o in state_attr('sensor.amazon_orders_ordered', 'orders') or []
        %} • **{{ o.subject }}**  Updated: {{ o.updated | as_timestamp |
        timestamp_custom('%b %d at %I:%M %p') }} [Open]({{ o.tracking_url }})
        Order ID: {{ o.order_id }} {{ '\n' }}{% else %} _None_ {% endfor %}
  - type: conditional
    conditions:
      - entity: sensor.amazon_orders_shipped
        state_not: "0"
    card:
      type: markdown
      title: 🚚 Shipped
      content: >
        {% for o in state_attr('sensor.amazon_orders_shipped', 'orders') or []
        %} • **{{ o.subject }}**   Updated: {{o.updated | as_timestamp |
        timestamp_custom('%b %d at %I:%M %p') }} [Track]({{ o.tracking_url }})
        Order ID: {{ o.order_id }} {{ '\n' }} {% else %} _None_ {% endfor %}
  - type: conditional
    conditions:
      - entity: sensor.amazon_orders_out_for_delivery
        state_not: "0"
    card:
      type: markdown
      title: 🚚 Out for Delivery
      content: >
        {% for o in state_attr('sensor.amazon_orders_out_for_delivery',
        'orders') or [] %} • **{{ o.subject }}**   Updated: {{o.updated |
        as_timestamp | timestamp_custom('%b %d at %I:%M %p') }} [Track]({{
        o.tracking_url }}) Order ID: {{ o.order_id }} {{ '\n' }} {% else %}
        _None_ {% endfor %}
  - type: conditional
    conditions:
      - entity: sensor.amazon_orders_delivered
        state_not: "0"
    card:
      type: markdown
      title: 📬 Delivered
      content: >
        {% for o in state_attr('sensor.amazon_orders_delivered', 'orders') or []
        %} • **{{ o.subject }}** Updated: {{o.updated | as_timestamp |
        timestamp_custom('%b %d at %I:%M %p') }} [Open]({{ o.tracking_url }})
        Order ID: {{ o.order_id }} {{ '\n' }} {% else %} _None_ {% endfor %}
  - type: horizontal-stack
    cards:
      - type: entities
        entities:
          - entity: input_text.amazon_order_purge_id
            name: Order ID to purge
            secondary_info: none
      - show_name: true
        show_icon: true
        type: button
        name: Purge order
        icon: mdi:delete
        tap_action:
          action: perform-action
          perform_action: script.purge_amazon_order
        hold_action:
          action: none
        show_state: false
        icon_height: 20px


```

## Upgrading from 1.x

Your entities, tracked orders and options carry over. Things that behave differently:

* Only mail from Amazon addresses is read. If you forward Amazon emails from another account, add the forwarding address under **Additional trusted senders**.
* Orders that have not been delivered and have had no email for 30 days are removed. Change or disable this under Options.
* `amazon_order_status.purge_order` now reports an error for an unknown order instead of only writing a log message.
* The login now uses a single "email address or username" field. Existing installs keep using the value they were already logging in with.
* Tracking links point straight at Amazon instead of going through Amazon's click-tracking redirect.

## Security notes

Your IMAP password is stored in Home Assistant's `.storage/core.config_entries` file in clear text, as with any integration that needs a password. Use an app password where your provider offers one, and keep your Home Assistant instance and its backups secure.

The sender check uses the email's From address. That keeps unrelated mail out, but a From address can be forged, so it is not proof that a message really came from Amazon. Links are only ever taken from `https` Amazon addresses, so a forged email cannot put a link to another site on your dashboard.

## Development

```
pip install -r requirements_test.txt
pytest
ruff check . && ruff format --check .
```

The email fixtures under `tests/fixtures` are synthetic. If Amazon's emails for your country are not recognised, please open an issue with the subject lines (and, if you can, a sample email with personal details removed).
