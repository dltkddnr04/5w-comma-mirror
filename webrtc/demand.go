package webrtcmirror

// SubscriberDemand reports current subscribers for one canonical feed and
// quality profile. It intentionally contains counts only, not peer identities.
type SubscriberDemand struct {
	Feed        string  `json:"id"`
	Profile     Profile `json:"profile"`
	Subscribers int     `json:"subscribers"`
}

// DemandSnapshot returns a fresh, canonical-order snapshot of subscriptions.
// Zero-count entries are included so a producer can make demand-driven choices.
func (b *Broker) DemandSnapshot() []SubscriberDemand {
	b.mu.Lock()
	defer b.mu.Unlock()
	result := make([]SubscriberDemand, 0, len(canonicalFeedIDs)*2)
	for _, feed := range canonicalFeedIDs {
		for _, profile := range [...]Profile{Primary, Secondary} {
			count := 0
			for _, sub := range b.subs[feed] {
				if sub.profile == profile && !sub.closed {
					count++
				}
			}
			result = append(result, SubscriberDemand{Feed: feed, Profile: profile, Subscribers: count})
		}
	}
	return result
}
