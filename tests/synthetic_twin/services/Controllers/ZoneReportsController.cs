namespace Atlas.DeviceService.Controllers;

[ApiController]
[Route("api/zone-reports/stats")]
public class ZoneReportsController : ControllerBase
{
    private readonly IMediator _mediator;

    public ZoneReportsController(IMediator mediator) => _mediator = mediator;

    [HttpGet]
    public async Task<IActionResult> Get(string organizationId)
        => Ok(await _mediator.Send(new GetZoneReportStats.Query(organizationId)));
}
