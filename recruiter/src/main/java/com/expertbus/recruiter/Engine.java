package com.expertbus.recruiter;

import java.util.Map;

/** Drives a run's exploration; whatever it leaves undecided is finished by the rules afterwards. */
interface Engine {

    String name();

    /**
     * Explores the run's stations through their scouts. May return with branches still open and
     * may throw (model unreachable, budget exhausted); the caller then finishes the run by rules.
     */
    void explore(Run run, Map<Run.Branch, StationScout> scouts) throws Exception;
}
