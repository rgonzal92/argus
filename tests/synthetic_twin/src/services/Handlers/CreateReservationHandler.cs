namespace Toolshed.Lending.Handlers;

public class CreateReservationHandler : IRequestHandler<CreateReservationCommand, ReservationDto>
{
    public Task<ReservationDto> Handle(CreateReservationCommand command, CancellationToken ct)
    {
        if (command.Days > 30) throw new ValidationException("a loan is at most 30 days");
        return Task.FromResult(new ReservationDto());
    }
}
