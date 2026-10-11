/** The founding-member offer on the waitlist page. Static on purpose: no
 * count of who has joined. The welcome email tells each of the first 100
 * that they're in. */
export default function OfferBanner() {
  return (
    <div className="offer-banner" role="note">
      <span className="offer-tag">Founding members</span>
      <p>
        <b>1 month free, then 30% off for life.</b> For the first 100 people on the list, starting
        when aanya is released.
      </p>
    </div>
  );
}
