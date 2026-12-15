# SPDX-License-Identifier: Apache-2.0
# Based on code from https://github.com/bachya/simplisafe-python/blob/dev/Makefile
.PHONY: docs docs-install docs-check
coverage:
	#Not implemented yet
	#poetry run py.test -s --verbose --cov-report term-missing --cov-report xml --cov=alexapy tests
bump:
	poetry run semantic-release release
	poetry run semantic-release changelog
bump_and_publish:
	poetry run semantic-release publish
check_vulns:
	poetry run safety check
clean:
	rm -rf dist/ build/ .egg alexapy.egg-info/
init: setup_env
	poetry install --with dev
lint: ruff docstyle typing
ruff:
	poetry run ruff check alexapy
docstyle:
	poetry run pydocstyle alexapy
# Use an isolated environment so Poetry's development dependencies cannot
# downgrade the documentation toolchain or overwrite docs/requirements.txt.
PYTHON ?= python3
DOCS_PYTHON ?= .venv-docs/bin/python
docs: docs-install docs-check
docs-install:
	$(PYTHON) -m venv .venv-docs
	.venv-docs/bin/python -m pip install -r docs/requirements.txt -e .
docs-check:
	$(DOCS_PYTHON) -m unittest discover -s tests -p 'test_docs_generator.py'
	$(DOCS_PYTHON) -m sphinx -E -b html -W --keep-going docs docs/_build/html
# publish:
# deprecated by semantic-release
# 	poetry run python setup.py sdist bdist_wheel
# 	poetry run twine upload dist/*
# 	rm -rf dist/ build/ .egg alexapy.egg-info/
setup_env:
	pip install poetry
test:
	poetry run pytest -vv -s --durations=20 -o faulthandler_timeout=60 \
		tests/test_alexaproxy.py \
		tests/test_rvh_pagination.py \
		tests/test_history_pages.py \
		tests/test_device_metadata.py \
		tests/test_device_settings.py \
		tests/test_alarm_sound_settings.py \
		tests/test_alarms.py \
		tests/test_calendar_events.py \
		tests/test_announcements.py \
		tests/test_alexa_lists.py \
		tests/test_equalizer.py \
		tests/test_echo_name_and_skills.py \
		tests/test_child_profiles.py \
		tests/test_request_profiles.py \
		tests/test_get_notifications_refactor.py \
		tests/test_login_form_action.py \
		tests/test_cookie_auth.py \
		tests/test_get_wake_words.py \
		tests/test_wake_word_settings.py \
		tests/test_personality_styles.py \
		tests/test_http2_chunked_directives.py \
		tests/test_notification_volume.py \
		tests/test_secureauth_enrollment.py \
		tests/test_secureauth_flowstate.py \
		tests/test_secureauth_register.py \
		tests/test_secureauth_store.py \
		tests/test_secureauth_tokens.py \
		tests/test_smart_home.py \
		tests/test_multiroom_groups.py \
		tests/test_smart_home_state.py \
		tests/test_graphql_light_control.py \
		tests/test_device_groups_gql.py \
		tests/test_media_sessions.py \
		tests/test_history_persons.py
typing:
	poetry run mypy --ignore-missing-imports alexapy
