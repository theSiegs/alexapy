# alexapy

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python version compatibility](https://img.shields.io/pypi/pyversions/alexapy)](https://pypi.org/project/alexapy)
[![Version on PyPi](https://img.shields.io/pypi/v/alexapy)](https://pypi.org/project/alexapy)
[![pipeline status](https://gitlab.com/keatontaylor/alexapy/badges/master/pipeline.svg)](https://gitlab.com/keatontaylor/alexapy/commits/master)
![PyPI - Downloads](https://img.shields.io/pypi/dd/alexapy)
![PyPI - Downloads](https://img.shields.io/pypi/dw/alexapy)
![PyPI - Downloads](https://img.shields.io/pypi/dm/alexapy)

Python Package for controlling Alexa devices (echo dot, etc) programmatically. This was originally designed for [alexa_media_player](https://github.com/custom-components/alexa_media_player) a custom_component for [Home Assistant](https://www.home-assistant.io/).

**NOTE:** Alexa has no official API; therefore, this library may stop
working at any time without warning.

# Credits

Originally inspired by [this blog](https://blog.loetzimmer.de/2017/10/amazon-alexa-hort-auf-die-shell-echo.html) [(GitHub)](https://github.com/thorsten-gehrig/alexa-remote-control).
Additional scaffolding from [simplisafe-python](https://github.com/bachya/simplisafe-python)

# Contributing

1.  [Check for open features/bugs](https://gitlab.com/keatontaylor/alexapy/issues)
    or [initiate a discussion on one](https://gitlab.com/keatontaylor/alexapy/issues/new).
2.  [Fork the repository](https://gitlab.com/keatontaylor/alexapy/forks/new).
3.  Install the dev environment: `make init`.
4.  Enter the virtual environment: `pipenv shell`
5.  Code your new feature or bug fix.
6.  Write a test that covers your new functionality.
7.  Update `README.md` with any new documentation.
8.  Run tests and ensure 100% code coverage for your contribution: `make coverage`
9.  Ensure you have no linting errors: `make lint`
10. Ensure you have typed your code correctly: `make typing`
11. Add yourself to `AUTHORS.md`.
12. Submit a pull request!

# License

[Apache-2.0](LICENSE). By providing a contribution, you agree the contribution is licensed under Apache-2.0.

# API Reference

[See the docs 📚](https://alexapy.readthedocs.io/en/latest/index.html).

## Smart-home device metadata

`await AlexaAPI.get_devices_gql(login)` returns the full smart-home endpoint
records. Each record can include `id`, `friendlyName`, `model` (`type` and
`value.text`/`value.locale`), `dmsIdentifier` (`deviceType` and `dsn`), and
`legacyAppliance`, including its `additionalApplianceDetails` JSON value.

`friendlyName` is the name the Alexa app shows. `legacyAppliance.friendlyName` can
differ from it, for example after the device was renamed in the app.

Match the DMS device type and serial number to the REST device list's `deviceType`
and `serialNumber`. Model metadata may be null or sealed; only use `PLAIN` values
as readable descriptions. Amazon can provide descriptions such as
`Echo Studio (2025 release)` or `Echo (4th Gen)`, but does not guarantee a model
name or hardware generation for every device. A release year is not a numbered
generation. The structure of `additionalApplianceDetails` is device-dependent.

`get_network_details(login)` continues to return only legacy appliance records,
including `additionalApplianceDetails`. Call `get_devices_gql(login)` when the
sibling endpoint model and DMS identifier metadata are needed.

## Smart-home groups and devices

Smart-home groups are the rooms of the Alexa app. Their members are the
`applianceId` values of `get_network_details(login)`.

- `get_appliance_groups(login)` returns the group documents (`groupId`, `name`,
  `applianceIds`, ...).
- `create_appliance_group(login, name, appliance_ids=None)` creates a group and
  returns its document, including the new `groupId`. Amazon does not return the
  new group, so it is found by its name among the groups that were not there
  before. If more than one new group has the name, for example because the same
  name was created in the Alexa app at the same moment, it returns `None`.
- `set_appliance_group_members(login, group_id, appliance_ids)` replaces the
  members. `rename_appliance_group(login, group_id, name)` renames the group and
  keeps its members. Both read the group first and send the rest of its document
  back unchanged.
- `delete_appliance_group(login, group_id)` deletes the group, not its devices.
- The group changes of one account (create, rename, members, delete) run one
  after the other, so overlapping calls cannot undo each other or return
  another call's group.
- `discover_appliances(login)` asks Alexa to search for new devices, like the
  device search of the Alexa app. Echo devices with a Zigbee hub search as well,
  so it can add devices that were not in the account before, without a group.

Device changes take the endpoint `id` of `get_devices_gql(login)`
(`amzn1.alexa.endpoint...`), not the `applianceId`:

- `set_endpoint_friendly_name(login, endpoint_id, name)` renames a device. Amazon
  rejects some names, for example names with an underscore.
- `set_endpoint_enabled(login, endpoint_id, enabled)` enables or disables a device.
- `forget_endpoint(login, endpoint_id)` deletes a device from the account.

The write methods return `True` when Amazon accepted the change.

## Echo devices and skills

- `rename_device(login, serial, device_type, device_account_id, name)` renames an
  Alexa device such as an Echo. The arguments are the `serialNumber`,
  `deviceType` and `deviceAccountId` of `get_devices(login)`.
- `get_skills(login)` returns the skills enabled for the account, each with
  `title`, `asin`, `productMetadata.skillId` and `productDetails.skillTypes`.
