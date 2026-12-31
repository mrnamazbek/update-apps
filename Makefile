PYTHON ?= python3
BIN_DIR ?= $(HOME)/.local/bin

.PHONY: test install-local

test:
	$(PYTHON) -m unittest discover -v

install-local:
	install -d "$(BIN_DIR)"
	install -m 644 app_channels.py "$(BIN_DIR)/app_channels.py"
	install -m 644 cask_repair.py "$(BIN_DIR)/cask_repair.py"
	install -m 644 dev_updates.py "$(BIN_DIR)/dev_updates.py"
	install -m 644 rustyard.py "$(BIN_DIR)/rustyard.py"
	install -m 644 skill_updates.py "$(BIN_DIR)/skill_updates.py"
	install -m 644 skill_merge.py "$(BIN_DIR)/skill_merge.py"
	install -m 644 skill_sources.py "$(BIN_DIR)/skill_sources.py"
	install -m 644 skill_index.py "$(BIN_DIR)/skill_index.py"
	install -m 644 update_apps_ui.py "$(BIN_DIR)/update_apps_ui.py"
	install -m 755 update_apps.py "$(BIN_DIR)/update-apps"
