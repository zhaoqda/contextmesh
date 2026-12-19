"""Method selection for the demo only. This example does not verify real credentials."""


def allows(config, audience, method):
    return (audience in config and method in ("email", "sms")
            and config[audience]["method"] == method)
