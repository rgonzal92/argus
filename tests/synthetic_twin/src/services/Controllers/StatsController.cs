namespace Toolshed.Lending.Controllers;

[ApiController]
[Route("api/stats")]
public class StatsController : ControllerBase
{
    private readonly IMediator _mediator;

    public StatsController(IMediator mediator) => _mediator = mediator;

    [HttpGet]
    public async Task<IActionResult> Get(string branch) => Ok(await _mediator.Send(new GetStats.Query(branch)));
}
