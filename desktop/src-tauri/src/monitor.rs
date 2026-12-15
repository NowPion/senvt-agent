use std::collections::HashSet;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Status {
    #[default]
    Checking,
    Offline,
    Unready,
    MissingUi,
    Ready,
}

#[derive(Default)]
pub struct Monitor {
    pub status: Status,
    pub opened: bool,
    alerts: Option<HashSet<String>>,
}

impl Monitor {
    pub fn update(&mut self, status: Status, retry: bool) -> (bool, bool) {
        let ready = status == Status::Ready;
        let open = ready && (!self.opened || retry);
        let notify = self.opened && ready != (self.status == Status::Ready);
        self.opened |= open;
        self.status = status;
        (open, notify)
    }

    pub fn count_new(&mut self, active: HashSet<String>) -> usize {
        let count = self.alerts.as_ref().map_or(0, |previous| active.difference(previous).count());
        self.alerts = Some(active);
        count
    }
}

#[cfg(test)]
mod tests {
    use super::{Monitor, Status::*};

    #[test]
    fn wait_for_both_health_and_ui_and_open_once() {
        let mut monitor = Monitor::default();
        for status in [Offline, Unready, MissingUi] {
            assert_eq!(monitor.update(status, false), (false, false));
        }
        assert_eq!(monitor.update(Ready, false), (true, false));
        assert_eq!(monitor.update(Ready, false), (false, false));
    }

    #[test]
    fn outages_notify_once_and_do_not_reload_work_in_progress() {
        let mut monitor = Monitor::default();
        monitor.update(Ready, false);
        assert_eq!(monitor.update(Offline, false), (false, true));
        assert_eq!(monitor.update(Unready, false), (false, false));
        assert_eq!(monitor.update(Ready, false), (false, true));
        assert_eq!(monitor.update(Ready, true), (true, false));
    }

    #[test]
    fn notify_for_new_alerts_only_even_when_total_does_not_change() {
        let mut monitor = Monitor::default();
        let alerts = |ids: &[&str]| ids.iter().map(|id| id.to_string()).collect();
        assert_eq!(monitor.count_new(alerts(&["old"])), 0);
        assert_eq!(monitor.count_new(alerts(&["old"])), 0);
        assert_eq!(monitor.count_new(alerts(&["new"])), 1);
        assert_eq!(monitor.count_new(alerts(&[])), 0);
        assert_eq!(monitor.count_new(alerts(&["a", "b"])), 2);
    }
}
