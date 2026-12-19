from rest_framework.throttling import SimpleRateThrottle


class TallyRegistrationThrottle(SimpleRateThrottle):
    scope = "tally_registration"
    rate = "10/hour"

    def get_cache_key(self, request, view):
        ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class TallyAgentSyncThrottle(SimpleRateThrottle):
    scope = "tally_agent_sync"
    rate = "240/min"

    def get_cache_key(self, request, view):
        agent = getattr(request, "auth", None)
        ident = getattr(agent, "identifier", None) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}
