import asyncio
from typing import Optional
import strawberry
from fastapi import Request
from strawberry.types import Info

from app.chennai_gtfs import _in_chennai_coverage, find_chennai_bus_routes
from app.chennai_metro import compute_chennai_transit_summary
from app.models.schemas import Booking, ModeEtaComparison, RouteRequest, SearchRequest, TransitSummary
from app.routes.bookings import _resolve_user, cancel_user_booking, fetch_user_bookings, persist_booking
from app.routes.rides import _log_search, compute_ride_options
from app.routes.route import get_route


@strawberry.type
class RouteInfoType:
    distance_km: float
    duration_min: int
    polyline: list[list[float]]
    is_interstate: bool
    provider: Optional[str] = None


@strawberry.type
class RideOptionType:
    id: str
    service: str
    type: str
    estimated_time: int
    estimated_price: float
    distance: float
    eco_friendly: bool
    is_public: bool
    operator: str
    is_estimate: bool
    fare_note: str
    redirect_url: str
    redirect_label: str


@strawberry.type
class BusStopType:
    stop_id: str
    name: str
    lat: float
    lon: float
    offset_min: int


@strawberry.type
class BusRouteMatchType:
    route_number: str
    route_name: str
    from_stop: str
    to_stop: str
    walk_from_km: float
    walk_to_km: float
    next_departure: str
    wait_min: int
    headway_min: int
    ride_min: int
    fare: float
    stop_count: int
    is_transfer: bool
    transfer_stop_name: Optional[str]
    stops: list[BusStopType]


@strawberry.type
class MetroStationSummaryType:
    station_id: str
    name: str
    lines: list[str]
    lat: float
    lon: float
    walk_km: float
    walk_min: int
    next_departure: Optional[str]
    wait_min: Optional[int]
    headway_min: int
    is_interchange: bool


@strawberry.type
class MetroCorridorNodeType:
    station_id: str
    name: str
    lines: list[str]
    lat: float
    lon: float
    is_interchange: bool


@strawberry.type
class UpcomingBusSummaryType:
    route_number: str
    route_name: str
    from_stop: str
    to_stop: Optional[str]
    walk_from_km: float
    walk_from_min: int
    next_departure: str
    wait_min: int
    headway_min: int
    ride_min: Optional[int]
    fare: Optional[float]
    stop_count: int


@strawberry.type
class ModeEtaComparisonType:
    mode: str
    label: str
    available: bool
    total_eta_min: Optional[int]
    walk_min: int
    wait_min: int
    ride_min: int
    transfer_min: int
    fare: Optional[float]
    summary: str
    feeder_bus_route: Optional[str]
    transfer_station: Optional[str]
    unavailable_reason: Optional[str]


@strawberry.type
class TransitSummaryType:
    in_chennai_coverage: bool
    nearest_metro_origin: Optional[MetroStationSummaryType]
    nearest_metro_dest: Optional[MetroStationSummaryType]
    metro_corridor_stations: list[MetroCorridorNodeType]
    upcoming_bus: Optional[UpcomingBusSummaryType]
    bus_only: ModeEtaComparisonType
    metro_only: ModeEtaComparisonType
    bus_plus_metro: ModeEtaComparisonType
    fastest_public_mode: Optional[str]


@strawberry.type
class TripSearchResultType:
    route: Optional[RouteInfoType]
    rides: list[RideOptionType]
    bus_routes: list[BusRouteMatchType]
    transit_summary: Optional[TransitSummaryType] = None


@strawberry.type
class BookingType:
    id: str
    user_id: str
    from_location: str
    to_location: str
    service: str
    ride_type: str
    price: float
    distance: float
    duration: int
    status: str


@strawberry.input
class TripSearchInput:
    from_location: str
    to_location: str
    from_lat: Optional[float] = None
    from_lon: Optional[float] = None
    to_lat: Optional[float] = None
    to_lon: Optional[float] = None


@strawberry.input
class CreateBookingInput:
    user_id: str
    from_location: str
    to_location: str
    service: str
    ride_type: str
    price: float
    distance: float
    duration: int
    status: str = "scheduled"


def _to_booking_type(booking: Booking) -> BookingType:
    return BookingType(
        id=booking.id or "",
        user_id=booking.user_id,
        from_location=booking.from_location,
        to_location=booking.to_location,
        service=booking.service,
        ride_type=booking.ride_type,
        price=booking.price,
        distance=booking.distance,
        duration=booking.duration,
        status=booking.status,
    )


def _resolve_request_user(request: Request) -> str:
    return _resolve_user(
        request.headers.get("x-user-id"),
        request.headers.get("authorization"),
        request.cookies.get("session_token"),
    )


def _to_mode_cmp_type(cmp: ModeEtaComparison) -> ModeEtaComparisonType:
    return ModeEtaComparisonType(
        mode=cmp.mode,
        label=cmp.label,
        available=cmp.available,
        total_eta_min=cmp.total_eta_min,
        walk_min=cmp.walk_min,
        wait_min=cmp.wait_min,
        ride_min=cmp.ride_min,
        transfer_min=cmp.transfer_min,
        fare=cmp.fare,
        summary=cmp.summary,
        feeder_bus_route=cmp.feeder_bus_route,
        transfer_station=cmp.transfer_station,
        unavailable_reason=cmp.unavailable_reason,
    )


def _to_transit_summary_type(ts: TransitSummary) -> TransitSummaryType:
    origin_st = (
        MetroStationSummaryType(
            station_id=ts.nearest_metro_origin.station_id,
            name=ts.nearest_metro_origin.name,
            lines=list(ts.nearest_metro_origin.lines),
            lat=ts.nearest_metro_origin.lat,
            lon=ts.nearest_metro_origin.lon,
            walk_km=ts.nearest_metro_origin.walk_km,
            walk_min=ts.nearest_metro_origin.walk_min,
            next_departure=ts.nearest_metro_origin.next_departure,
            wait_min=ts.nearest_metro_origin.wait_min,
            headway_min=ts.nearest_metro_origin.headway_min,
            is_interchange=ts.nearest_metro_origin.is_interchange,
        )
        if ts.nearest_metro_origin
        else None
    )
    dest_st = (
        MetroStationSummaryType(
            station_id=ts.nearest_metro_dest.station_id,
            name=ts.nearest_metro_dest.name,
            lines=list(ts.nearest_metro_dest.lines),
            lat=ts.nearest_metro_dest.lat,
            lon=ts.nearest_metro_dest.lon,
            walk_km=ts.nearest_metro_dest.walk_km,
            walk_min=ts.nearest_metro_dest.walk_min,
            next_departure=ts.nearest_metro_dest.next_departure,
            wait_min=ts.nearest_metro_dest.wait_min,
            headway_min=ts.nearest_metro_dest.headway_min,
            is_interchange=ts.nearest_metro_dest.is_interchange,
        )
        if ts.nearest_metro_dest
        else None
    )
    corridor = [
        MetroCorridorNodeType(
            station_id=n.station_id,
            name=n.name,
            lines=list(n.lines),
            lat=n.lat,
            lon=n.lon,
            is_interchange=n.is_interchange,
        )
        for n in ts.metro_corridor_stations
    ]
    upcoming = (
        UpcomingBusSummaryType(
            route_number=ts.upcoming_bus.route_number,
            route_name=ts.upcoming_bus.route_name,
            from_stop=ts.upcoming_bus.from_stop,
            to_stop=ts.upcoming_bus.to_stop,
            walk_from_km=ts.upcoming_bus.walk_from_km,
            walk_from_min=ts.upcoming_bus.walk_from_min,
            next_departure=ts.upcoming_bus.next_departure,
            wait_min=ts.upcoming_bus.wait_min,
            headway_min=ts.upcoming_bus.headway_min,
            ride_min=ts.upcoming_bus.ride_min,
            fare=ts.upcoming_bus.fare,
            stop_count=ts.upcoming_bus.stop_count,
        )
        if ts.upcoming_bus
        else None
    )
    return TransitSummaryType(
        in_chennai_coverage=ts.in_chennai_coverage,
        nearest_metro_origin=origin_st,
        nearest_metro_dest=dest_st,
        metro_corridor_stations=corridor,
        upcoming_bus=upcoming,
        bus_only=_to_mode_cmp_type(ts.bus_only),
        metro_only=_to_mode_cmp_type(ts.metro_only),
        bus_plus_metro=_to_mode_cmp_type(ts.bus_plus_metro),
        fastest_public_mode=ts.fastest_public_mode,
    )


def _compute_chennai_bundle_sync(
    input: TripSearchInput,
) -> tuple[list[dict], TransitSummary]:
    bus_routes = find_chennai_bus_routes(
        from_lat=input.from_lat,
        from_lon=input.from_lon,
        to_lat=input.to_lat,
        to_lon=input.to_lon,
    )
    summary = compute_chennai_transit_summary(
        from_lat=input.from_lat,
        from_lon=input.from_lon,
        to_lat=input.to_lat,
        to_lon=input.to_lon,
        from_name=input.from_location,
        to_name=input.to_location,
        is_interstate=False,
        bus_routes=bus_routes,
    )
    return bus_routes, summary


@strawberry.type
class Query:
    @strawberry.field
    async def trip_search(self, input: TripSearchInput) -> TripSearchResultType:
        """Aggregate road routing and ride pricing options in a single GraphQL round trip."""
        search_req = SearchRequest(
            from_location=input.from_location,
            to_location=input.to_location,
            from_lat=input.from_lat,
            from_lon=input.from_lon,
            to_lat=input.to_lat,
            to_lon=input.to_lon,
        )

        route_info: Optional[RouteInfoType] = None
        has_coords = (
            input.from_lat is not None
            and input.from_lon is not None
            and input.to_lat is not None
            and input.to_lon is not None
        )
        in_chennai_coords = bool(
            has_coords
            and _in_chennai_coverage(input.from_lat, input.from_lon)  # type: ignore[arg-type]
            and _in_chennai_coverage(input.to_lat, input.to_lon)      # type: ignore[arg-type]
        )

        distance_km: Optional[float] = None
        duration_min: Optional[int] = None
        is_interstate = False
        matched_bus_routes: list[dict] = []
        transit_summary_model: TransitSummary

        try:
            running_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if has_coords:
            route_req = RouteRequest(
                from_lat=input.from_lat,  # type: ignore[arg-type]
                from_lon=input.from_lon,  # type: ignore[arg-type]
                to_lat=input.to_lat,      # type: ignore[arg-type]
                to_lon=input.to_lon,      # type: ignore[arg-type]
                from_name=input.from_location,
                to_name=input.to_location,
            )
            if running_loop is not None and in_chennai_coords:
                route_res, (chennai_buses, chennai_summary) = await asyncio.gather(
                    get_route(route_req),
                    asyncio.to_thread(_compute_chennai_bundle_sync, input),
                )
                if route_res.is_interstate:
                    matched_bus_routes = []
                    transit_summary_model = compute_chennai_transit_summary(
                        from_lat=input.from_lat,
                        from_lon=input.from_lon,
                        to_lat=input.to_lat,
                        to_lon=input.to_lon,
                        from_name=input.from_location,
                        to_name=input.to_location,
                        distance_km=route_res.distance_km,
                        is_interstate=True,
                    )
                else:
                    matched_bus_routes = chennai_buses
                    transit_summary_model = chennai_summary
            else:
                route_res = await get_route(route_req)
                if in_chennai_coords and not route_res.is_interstate:
                    matched_bus_routes, transit_summary_model = _compute_chennai_bundle_sync(input)
                else:
                    matched_bus_routes = []
                    transit_summary_model = compute_chennai_transit_summary(
                        from_lat=input.from_lat,
                        from_lon=input.from_lon,
                        to_lat=input.to_lat,
                        to_lon=input.to_lon,
                        from_name=input.from_location,
                        to_name=input.to_location,
                        distance_km=route_res.distance_km,
                        is_interstate=route_res.is_interstate,
                    )

            distance_km = route_res.distance_km
            duration_min = route_res.duration_min
            is_interstate = route_res.is_interstate
            route_info = RouteInfoType(
                distance_km=route_res.distance_km,
                duration_min=route_res.duration_min,
                polyline=route_res.polyline,
                is_interstate=route_res.is_interstate,
                provider=route_res.provider,
            )
        else:
            transit_summary_model = compute_chennai_transit_summary(
                from_lat=None,
                from_lon=None,
                to_lat=None,
                to_lon=None,
                from_name=input.from_location,
                to_name=input.to_location,
                is_interstate=False,
            )

        ride_options = [
            RideOptionType(
                id=opt.id,
                service=opt.service,
                type=opt.type,
                estimated_time=opt.estimated_time,
                estimated_price=opt.estimated_price,
                distance=opt.distance,
                eco_friendly=opt.eco_friendly,
                is_public=opt.is_public,
                operator=opt.operator,
                is_estimate=opt.is_estimate,
                fare_note=opt.fare_note,
                redirect_url=opt.redirect_url,
                redirect_label=opt.redirect_label,
            )
            for opt in compute_ride_options(
                search_req,
                distance_km=distance_km,
                duration_min=duration_min,
                is_interstate=is_interstate,
                bus_routes=matched_bus_routes,
                transit_summary=transit_summary_model,
            )
        ]

        gql_bus_routes = [
            BusRouteMatchType(
                route_number=br["route_number"],
                route_name=br["route_name"],
                from_stop=br["from_stop"],
                to_stop=br["to_stop"],
                walk_from_km=br["walk_from_km"],
                walk_to_km=br["walk_to_km"],
                next_departure=br["next_departure"],
                wait_min=br["wait_min"],
                headway_min=br["headway_min"],
                ride_min=br["ride_min"],
                fare=br["fare"],
                stop_count=br["stop_count"],
                is_transfer=bool(br.get("is_transfer", False)),
                transfer_stop_name=br.get("transfer_stop_name"),
                stops=[
                    BusStopType(
                        stop_id=st["stop_id"],
                        name=st["name"],
                        lat=st["lat"],
                        lon=st["lon"],
                        offset_min=st["offset_min"],
                    )
                    for st in br.get("stops", [])
                ],
            )
            for br in matched_bus_routes
        ]

        # Fire-and-forget search logging when running inside an event loop
        if running_loop is not None:
            running_loop.create_task(_log_search(input.from_location, input.to_location))

        return TripSearchResultType(
            route=route_info,
            rides=ride_options,
            bus_routes=gql_bus_routes,
            transit_summary=_to_transit_summary_type(transit_summary_model),
        )

    @strawberry.field
    async def bookings(self, info: Info, user_id: Optional[str] = None) -> list[BookingType]:
        """Fetch bookings for the authenticated caller with strict IDOR enforcement."""
        request: Request = info.context["request"]
        x_user_id = request.headers.get("x-user-id")
        if user_id == "guest" or (x_user_id and x_user_id.strip() == "guest"):
            return []

        caller_id = _resolve_request_user(request)
        target_user_id = user_id or caller_id
        rows = await fetch_user_bookings(caller_id, target_user_id)
        return [_to_booking_type(b) for b in rows]


@strawberry.type
class Mutation:
    @strawberry.mutation
    async def create_booking(self, info: Info, input: CreateBookingInput) -> BookingType:
        """Create a booking for the authenticated caller."""
        request: Request = info.context["request"]
        caller_id = _resolve_request_user(request)
        booking = Booking(
            user_id=input.user_id,
            from_location=input.from_location,
            to_location=input.to_location,
            service=input.service,
            ride_type=input.ride_type,
            price=input.price,
            distance=input.distance,
            duration=input.duration,
            status=input.status,
        )
        saved = await persist_booking(caller_id, booking)
        return _to_booking_type(saved)

    @strawberry.mutation
    async def cancel_booking(self, info: Info, booking_id: str) -> BookingType:
        """Cancel a booking owned by the authenticated caller."""
        request: Request = info.context["request"]
        caller_id = _resolve_request_user(request)
        canceled = await cancel_user_booking(caller_id, booking_id)
        return _to_booking_type(canceled)


schema = strawberry.Schema(query=Query, mutation=Mutation)


async def get_graphql_context(request: Request) -> dict[str, Request]:
    return {"request": request}
